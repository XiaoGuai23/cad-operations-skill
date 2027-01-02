"""Curve-native P&ID topological netlist extraction and verification (``cad-pid-netlist/v1``).

Samples straight and curved conductor primitives (``LINE``, ``ARC``, ``LWPOLYLINE`` with exact
``bulge`` arcs, ``POLYLINE``, ``SPLINE``, and ``ELLIPSE``), indexes segments in a uniform 2D
spatial hash grid, extracts equipment/valves/check-valves/instruments/off-page-connectors and
connection ports, splits inline pass-through pipes across 2-port valves, bridges collinear pipes
across schematic jumper arcs without shorting to crossed pipes, resolves T-junctions and stream
labels, and detects topological & hydraulic P&ID defects:

- ``DANGLING_NET_END``
- ``UNLABELLED_STREAM``
- ``CHECK_VALVE_DIRECTION_CONFLICT``
- ``UNINTENDED_CROSS_CONNECTION``
"""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
import gc
from hashlib import sha256
import marshal
from math import acos, atan2, ceil, cos, degrees, floor, hypot, isfinite, pi, radians, sin, sqrt, tau
from operator import attrgetter
from pathlib import Path
import re
from threading import Lock, local
from typing import Any
from weakref import ref

import ezdxf
from ezdxf.math import BSpline, bulge_to_arc, distance_point_line_3d, fit_points_to_cad_cv
from ezdxf.math import Vec3 as _FastVec3

from cad_skill_core.dxf_safety import _READONLY_PARSE_SCOPE

PID_NETLIST_SCHEMA = "cad-pid-netlist/v1"
PID_VERIFICATION_SCHEMA = "cad-pid-netlist-verification/v1"

_SHEET_IGNORE_LAYERS = frozenset(
    {
        "FRAME",
        "BORDER",
        "TITLE",
        "TITLEBLOCK",
        "TITLE_BLOCK",
        "THIN",
        "DEFPOINTS",
        "DIM",
        "DIMS",
        "DIMENSION",
        "LEGEND",
        "TABLE",
        "BOM",
        "GRID",
        "AXIS",
        "HATCH",
        "VIEWPORT",
    }
)

_CONDUCTOR_ONLY_IGNORE_LAYERS = _SHEET_IGNORE_LAYERS | frozenset(
    {
        "TEXT",
        "TEXTS",
        "ANNO",
        "ANNOTATION",
        "NOTES",
        "LABEL",
        "LABELS",
        "TAG",
        "TAGS",
    }
)

_TEXT_IGNORE_LAYERS = frozenset(
    {
        "FRAME",
        "BORDER",
        "TITLE",
        "TITLEBLOCK",
        "TITLE_BLOCK",
        "LEGEND",
        "TABLE",
        "BOM",
        "DEFPOINTS",
        "DIM",
        "DIMS",
        "GRID",
        "AXIS",
    }
)

_COMPONENT_LAYER_TOKENS = frozenset(
    {
        "EQUIP",
        "EQUIPMENT",
        "VALVE",
        "VALVES",
        "INST",
        "INSTRUMENT",
        "INSTRUMENTS",
        "SYMBOL",
        "SYMBOLS",
        "PUMP",
        "VESSEL",
        "REACTOR",
        "TANK",
        "OPC",
    }
)

_SIGNAL_LAYER_SUBSTRS = ("INST", "SIG", "CTRL", "DASH", "CAPIL", "IMPULSE", "PNEUM", "ELEC_SIG")
_SIGNAL_LINETYPE_SUBSTRS = ("DASH", "DOT", "HIDDEN", "PHANTOM", "DIVIDE")

# Regex patterns for P&ID tags and stream labels
_RE_CHECK_VALVE_TAG = re.compile(
    r"^(?:CV|NRV|CHK|ZHV)[-_ ]?\d*[A-Z0-9-]*$|.*(?:止回阀|单向阀|逆止阀).*",
    re.IGNORECASE,
)
_RE_VALVE_TAG = re.compile(
    r"^(?:XV|FV|FCV|HV|PV|PCV|TV|TCV|LV|LCV|SV|BV|GV|KV|MV|AV|PRV|PSV|BDV|VLV|VALVE)[-_ ]?\d+[A-Z0-9-]*$"
    r"|.*(?:闸阀|截止阀|球阀|蝶阀|调节阀|切断阀|手动阀|安全阀|隔膜阀|旋塞阀).*",
    re.IGNORECASE,
)
_RE_INSTRUMENT_TAG = re.compile(
    r"^(?:FT|FE|FI|FIC|FIT|PT|PE|PI|PIC|PIT|PDT|PDI|TT|TE|TI|TIC|TIT|LT|LE|LI|LIC|LIT|AT|AE|AI|AIC|AIT|FQ|FY|PY|TY|LY)[-_ ]?\d+[A-Z0-9-]*$",
    re.IGNORECASE,
)
_RE_INSTRUMENT_PREFIX_ONLY = re.compile(
    r"^(?:FT|FE|FI|FIC|FIT|PT|PE|PI|PIC|PIT|PDT|PDI|TT|TE|TI|TIC|TIT|LT|LE|LI|LIC|LIT|AT|AE|AI|AIC|AIT)$",
    re.IGNORECASE,
)
_RE_OPC_TAG = re.compile(
    r"^(?:OPC(?:[-_ :]\S*|\d+[A-Z0-9-]*)?|FROM(?:[-_ :]\S.*|\d+[A-Z0-9-]*)?|TO(?:[-_ :]\S.*|\d+[A-Z0-9-]*)?)$"
    r"|^(?:来自|去往|接至|引自|自界区|至界区)\S*$",
    re.IGNORECASE,
)
_RE_EQUIP_PUMP = re.compile(r"^(?:P|PM|PU)[-_ ]?\d+[A-Z0-9-/]*$|.*(?:PUMP|离心泵|给料泵|循环泵|输送泵|计量泵).*", re.IGNORECASE)
_RE_EQUIP_REACTOR = re.compile(r"^R[-_ ]?\d+[A-Z0-9-/]*$|.*(?:REACTOR|反应釜|反应器).*", re.IGNORECASE)
_RE_EQUIP_TANK = re.compile(r"^(?:TK|T)[-_ ]?\d+[A-Z0-9-/]*$|.*(?:TANK|储罐|贮罐|计量罐|原料罐|产品罐).*", re.IGNORECASE)
_RE_EQUIP_VESSEL = re.compile(
    r"^(?:V|D|FA|KO)[-_ ]?\d+[A-Z0-9-/]*$|.*(?:VESSEL|DRUM|SEPARATOR|容器|分离器|缓冲罐|闪蒸罐).*",
    re.IGNORECASE,
)
_RE_EQUIP_HEX = re.compile(
    r"^(?:E|HX|HE)[-_ ]?\d+[A-Z0-9-/]*$|.*(?:EXCHANGER|HEX|COOLER|HEATER|CONDENSER|REBOILER|换热器|冷却器|冷凝器|加热器|再沸器).*",
    re.IGNORECASE,
)
_RE_EQUIP_OTHER = re.compile(
    r"^(?:C|K|F|M|B|A|S|G)[-_ ]\d+[A-Z0-9-/]*$|.*(?:COMPRESSOR|COLUMN|TOWER|FILTER|BLOWER|MIXER|压缩机|塔|过滤器|风机|搅拌器).*",
    re.IGNORECASE,
)

_RE_EXPLICIT_STREAM = re.compile(
    r"^(?:PL|SL|CW|CWS|CWR|SW|NG|STM|LS|MS|HS|BFW|IA|PA|N2|O2|H2|FG|FL|DR|VT|PW|RW|WW|CHW|HWS|HWR|PR|LP|MP|HP|PROCESS|PIPE|LINE|STREAM)[-_ #]?\d*[A-Z0-9-/\"]*"
    r"|^\d+(?:\"|mm)?[-/][A-Z]{1,6}[-/]\d+[A-Z0-9-/\"]*"
    r"|.*\bDN\s*\d+\b.*"
    r"|^(?:管线|管道|物料|流股|介质)\S*",
    re.IGNORECASE,
)
_RE_PURE_PIPE_SPEC = re.compile(r"^(?:DN\s*\d+|PN\s*\d+|\d+\s*(?:MM|\")|CS|SS\d*|SCH\s*\d+)$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Uniform 2D Spatial Hash Grid
# ---------------------------------------------------------------------------


class _InlineIntCellMap(dict):  # type: ignore[type-arg]
    """Flat cell map storing scalar `int` inline for 1-item cells while returning iterables from `.get()`."""

    __slots__ = ()

    def get(self, key: int, default: Any = None) -> Any:
        val = dict.get(self, key)
        if val is None:
            return default
        return val if type(val) is list else (val,)


def _seg_intersects_expanded_aabb(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    xmin: float,
    ymin: float,
    xmax: float,
    ymax: float,
) -> bool:
    """Return `True` if segment `(x0, y0)-(x1, y1)` intersects axis-aligned box `[xmin, ymin, xmax, ymax]`."""
    dx = x1 - x0
    dy = y1 - y0
    t0, t1 = 0.0, 1.0
    for p_lb, q_lb in ((-dx, x0 - xmin), (dx, xmax - x0), (-dy, y0 - ymin), (dy, ymax - y0)):
        if abs(p_lb) <= 1e-12:
            if q_lb < -1e-9:
                return False
        else:
            r_lb = q_lb / p_lb
            if p_lb < 0.0:
                if r_lb > t1:
                    return False
                if r_lb > t0:
                    t0 = r_lb
            else:
                if r_lb < t0:
                    return False
                if r_lb < t1:
                    t1 = r_lb
    return t0 <= t1 + 1e-9


class UniformSpatialGrid2D:
    """Zero-GC flat 2D spatial hash grid with packed 64-bit integer keys, single-int inline values, and halo-aware DDA."""

    _MAX_AABB_CELLS = 4096
    _MAX_DDA_STEPS = 25000
    _COORD_LIM = 0x7FFFFFFF

    def __init__(self, cell_size: float) -> None:
        self.cell_size = max(float(cell_size), 1.0)
        self._inv = 1.0 / self.cell_size
        self._cells: _InlineIntCellMap = _InlineIntCellMap()
        self._oversized: list[tuple[int, float, float, float, float]] = []
        self._oversized_seg_meta: list[tuple[float, float, float, float, float] | None] = []

    def insert_aabb(
        self,
        item_id: int,
        xmin_or_aabb: float | Sequence[float],
        ymin: float | None = None,
        xmax: float | None = None,
        ymax: float | None = None,
    ) -> None:
        if not isinstance(xmin_or_aabb, (float, int)) and isinstance(xmin_or_aabb, Sequence):
            x0, y0, x1, y1 = (
                float(xmin_or_aabb[0]),
                float(xmin_or_aabb[1]),
                float(xmin_or_aabb[2]),
                float(xmin_or_aabb[3]),
            )
        else:
            assert ymin is not None and xmax is not None and ymax is not None
            x0, y0, x1, y1 = float(xmin_or_aabb), float(ymin), float(xmax), float(ymax)
        if x0 > x1:
            x0, x1 = x1, x0
        if y0 > y1:
            y0, y1 = y1, y0
        ix0 = floor(x0 * self._inv)
        iy0 = floor(y0 * self._inv)
        ix1 = floor(x1 * self._inv)
        iy1 = floor(y1 * self._inv)
        n_cells = (ix1 - ix0 + 1) * (iy1 - iy0 + 1)
        lim = self._COORD_LIM
        if (
            n_cells > self._MAX_AABB_CELLS
            or ix0 < -lim
            or ix1 > lim
            or iy0 < -lim
            or iy1 > lim
        ):
            # Diagonal / plant-wide bounding boxes must never allocate O(W*H) empty off-diagonal buckets!
            self._oversized.append((item_id, x0, y0, x1, y1))
            self._oversized_seg_meta.append(None)
            return
        cells: dict[int, Any] = self._cells
        for ix in range(ix0, ix1 + 1):
            ix_hi = ix << 32
            for iy in range(iy0, iy1 + 1):
                key = ix_hi | (iy & 0xFFFFFFFF)
                if key not in cells:
                    cells[key] = item_id
                else:
                    prev = cells[key]
                    if type(prev) is list:
                        if prev[-1] != item_id and item_id not in prev:
                            prev.append(item_id)
                    elif prev != item_id:
                        cells[key] = [prev, item_id]

    def insert_segment(
        self,
        item_id: int,
        x0: float,
        y0: float,
        x1: float,
        y1: float,
        pad: float = 0.0,
    ) -> None:
        """Rasterize segment `(x0, y0) -> (x1, y1)` using zero-GC Amanatides-Woo 2D supercover DDA."""
        inv = self._inv
        cells: dict[int, Any] = self._cells
        gx = floor(x0 * inv)
        gy = floor(y0 * inv)
        gx_end = floor(x1 * inv)
        gy_end = floor(y1 * inv)
        lim = self._COORD_LIM

        # Ultra-fast axis-aligned grid-row / grid-column path when `pad <= 0` (covers 95%+ of orthogonal P&ID pipes)
        if pad <= 0.0 and -lim <= gx <= lim and -lim <= gx_end <= lim and -lim <= gy <= lim and -lim <= gy_end <= lim:
            if gy == gy_end:
                dx_abs = abs(gx_end - gx)
                if dx_abs <= self._MAX_DDA_STEPS:
                    gy_lo = gy & 0xFFFFFFFF
                    if dx_abs == 0:
                        k0 = (gx << 32) | gy_lo
                        if k0 not in cells:
                            cells[k0] = item_id
                        else:
                            p0 = cells[k0]
                            if type(p0) is list:
                                if p0[-1] != item_id and item_id not in p0:
                                    p0.append(item_id)
                            elif p0 != item_id:
                                cells[k0] = [p0, item_id]
                    else:
                        x_lo_i = gx if gx <= gx_end else gx_end
                        x_hi_i = gx_end if gx <= gx_end else gx
                        for cx_i in range(x_lo_i, x_hi_i + 1):
                            kc = (cx_i << 32) | gy_lo
                            if kc not in cells:
                                cells[kc] = item_id
                            else:
                                pc = cells[kc]
                                if type(pc) is list:
                                    if pc[-1] != item_id and item_id not in pc:
                                        pc.append(item_id)
                                elif pc != item_id:
                                    cells[kc] = [pc, item_id]
                    return
            elif gx == gx_end:
                dy_abs = abs(gy_end - gy)
                if dy_abs <= self._MAX_DDA_STEPS:
                    gx_hi = gx << 32
                    y_lo_i = gy if gy <= gy_end else gy_end
                    y_hi_i = gy_end if gy <= gy_end else gy
                    for cy_i in range(y_lo_i, y_hi_i + 1):
                        kc = gx_hi | (cy_i & 0xFFFFFFFF)
                        if kc not in cells:
                            cells[kc] = item_id
                        else:
                            pc = cells[kc]
                            if type(pc) is list:
                                if pc[-1] != item_id and item_id not in pc:
                                    pc.append(item_id)
                            elif pc != item_id:
                                cells[kc] = [pc, item_id]
                    return

        pad_eff = float(pad) if pad > 0.0 else 0.0
        halo = max(0, ceil(pad_eff * inv)) if pad_eff > 0.0 else 0
        halo_area = (2 * halo + 1) * (2 * halo + 1)
        steps_lim = abs(gx_end - gx) + abs(gy_end - gy) + 2
        if (
            steps_lim * halo_area > self._MAX_DDA_STEPS
            or gx < -lim
            or gx > lim
            or gy < -lim
            or gy > lim
            or gx_end < -lim
            or gx_end > lim
            or gy_end < -lim
            or gy_end > lim
        ):
            self._oversized.append(
                (item_id, min(x0, x1) - pad_eff, min(y0, y1) - pad_eff, max(x0, x1) + pad_eff, max(y0, y1) + pad_eff)
            )
            self._oversized_seg_meta.append((x0, y0, x1, y1, pad_eff + self.cell_size))
            return

        if halo == 0:
            key0 = (gx << 32) | (gy & 0xFFFFFFFF)
            if key0 not in cells:
                cells[key0] = item_id
            else:
                prev0 = cells[key0]
                if type(prev0) is list:
                    if prev0[-1] != item_id and item_id not in prev0:
                        prev0.append(item_id)
                elif prev0 != item_id:
                    cells[key0] = [prev0, item_id]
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
                diff_t = t_max_x - t_max_y
                if -1e-12 <= diff_t <= 1e-12:
                    # Exact grid corner crossing -> supercover marks both adjacent cells!
                    k_sx = ((gx + step_x) << 32) | (gy & 0xFFFFFFFF)
                    if k_sx not in cells:
                        cells[k_sx] = item_id
                    else:
                        p_sx = cells[k_sx]
                        if type(p_sx) is list:
                            if p_sx[-1] != item_id and item_id not in p_sx:
                                p_sx.append(item_id)
                        elif p_sx != item_id:
                            cells[k_sx] = [p_sx, item_id]

                    k_sy = (gx << 32) | ((gy + step_y) & 0xFFFFFFFF)
                    if k_sy not in cells:
                        cells[k_sy] = item_id
                    else:
                        p_sy = cells[k_sy]
                        if type(p_sy) is list:
                            if p_sy[-1] != item_id and item_id not in p_sy:
                                p_sy.append(item_id)
                        elif p_sy != item_id:
                            cells[k_sy] = [p_sy, item_id]

                    gx += step_x
                    gy += step_y
                    t_max_x += t_delta_x
                    t_max_y += t_delta_y
                elif diff_t < 0.0:
                    gx += step_x
                    t_max_x += t_delta_x
                else:
                    gy += step_y
                    t_max_y += t_delta_y

                k_cur = (gx << 32) | (gy & 0xFFFFFFFF)
                if k_cur not in cells:
                    cells[k_cur] = item_id
                else:
                    p_cur = cells[k_cur]
                    if type(p_cur) is list:
                        if p_cur[-1] != item_id and item_id not in p_cur:
                            p_cur.append(item_id)
                    elif p_cur != item_id:
                        cells[k_cur] = [p_cur, item_id]
            return

        def _mark_halo(cx: int, cy: int) -> None:
            for hx in range(cx - halo, cx + halo + 1):
                hx_hi = hx << 32
                for hy in range(cy - halo, cy + halo + 1):
                    key = hx_hi | (hy & 0xFFFFFFFF)
                    if key not in cells:
                        cells[key] = item_id
                    else:
                        prev = cells[key]
                        if type(prev) is list:
                            if prev[-1] != item_id and item_id not in prev:
                                prev.append(item_id)
                        elif prev != item_id:
                            cells[key] = [prev, item_id]

        _mark_halo(gx, gy)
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
                _mark_halo(gx + step_x, gy)
                _mark_halo(gx, gy + step_y)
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
            _mark_halo(gx, gy)

    def query_aabb(self, xmin: float, ymin: float, xmax: float, ymax: float) -> set[int]:
        if xmin > xmax:
            xmin, xmax = xmax, xmin
        if ymin > ymax:
            ymin, ymax = ymax, ymin
        inv = self._inv
        ix0 = floor(xmin * inv)
        iy0 = floor(ymin * inv)
        ix1 = floor(xmax * inv)
        iy1 = floor(ymax * inv)
        out: set[int] = set()
        cells: dict[int, Any] = self._cells
        if (ix1 - ix0 + 1) * (iy1 - iy0 + 1) > self._MAX_AABB_CELLS:
            for bucket in cells.values():
                if type(bucket) is list:
                    out.update(bucket)
                else:
                    out.add(bucket)
        else:
            for ix in range(ix0, ix1 + 1):
                ix_hi = ix << 32
                for iy in range(iy0, iy1 + 1):
                    key_q = ix_hi | (iy & 0xFFFFFFFF)
                    if key_q in cells:
                        bucket = cells[key_q]
                        if type(bucket) is list:
                            out.update(bucket)
                        else:
                            out.add(bucket)
        if self._oversized:
            for idx_ov, (item_id, ox0, oy0, ox1, oy1) in enumerate(self._oversized):
                if ox1 < xmin or ox0 > xmax or oy1 < ymin or oy0 > ymax:
                    continue
                smeta = self._oversized_seg_meta[idx_ov]
                if smeta is None or _seg_intersects_expanded_aabb(
                    smeta[0],
                    smeta[1],
                    smeta[2],
                    smeta[3],
                    xmin - smeta[4],
                    ymin - smeta[4],
                    xmax + smeta[4],
                    ymax + smeta[4],
                ):
                    out.add(item_id)
        return out

    def query_point(self, x: float, y: float, radius: float) -> set[int]:
        xmin = x - radius
        xmax = x + radius
        ymin = y - radius
        ymax = y + radius
        inv = self._inv
        ix0 = floor(xmin * inv)
        iy0 = floor(ymin * inv)
        ix1 = floor(xmax * inv)
        iy1 = floor(ymax * inv)
        out: set[int] = set()
        cells: dict[int, Any] = self._cells
        if (ix1 - ix0 + 1) * (iy1 - iy0 + 1) > self._MAX_AABB_CELLS:
            for bucket in cells.values():
                if type(bucket) is list:
                    out.update(bucket)
                else:
                    out.add(bucket)
        else:
            for ix in range(ix0, ix1 + 1):
                ix_hi = ix << 32
                for iy in range(iy0, iy1 + 1):
                    key_q = ix_hi | (iy & 0xFFFFFFFF)
                    if key_q in cells:
                        bucket = cells[key_q]
                        if type(bucket) is list:
                            out.update(bucket)
                        else:
                            out.add(bucket)
        if self._oversized:
            for idx_ov, (item_id, ox0, oy0, ox1, oy1) in enumerate(self._oversized):
                if ox1 < xmin or ox0 > xmax or oy1 < ymin or oy0 > ymax:
                    continue
                smeta = self._oversized_seg_meta[idx_ov]
                if smeta is None or _seg_intersects_expanded_aabb(
                    smeta[0],
                    smeta[1],
                    smeta[2],
                    smeta[3],
                    xmin - smeta[4],
                    ymin - smeta[4],
                    xmax + smeta[4],
                    ymax + smeta[4],
                ):
                    out.add(item_id)
        return out


# ---------------------------------------------------------------------------
# Internal Data Structures
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _TextItem:
    handle: str
    layer: str
    text: str
    cx: float
    cy: float
    height: float
    rotation_deg: float
    aabb: tuple[float, float, float, float]
    bound_to_component: bool = False


@dataclass(slots=True)
class _ArcMeta:
    cx: float
    cy: float
    radius: float
    start_rad: float
    ccw_sweep_rad: float
    x1: float
    y1: float
    x2: float
    y2: float


@dataclass(slots=True)
class _ScaledBlockVariant:
    rxmin: float
    rymin: float
    rxmax: float
    rymax: float
    rel_ports: tuple[tuple[float, float], ...]
    rel_cand_ports: tuple[tuple[float, float], ...]
    internal_texts: tuple[str, ...]
    internal_tag: str
    is_geom_cv: bool
    geom_cv_uv: tuple[float, float] | None
    has_bowtie: bool
    single_tri_rel_verts: tuple[tuple[float, float], ...] | None


@dataclass(slots=True)
class _ComponentRec:
    comp_id: str
    handle: str
    handles: list[str]
    tag: str
    kind: str  # "check_valve" | "valve" | "instrument" | "off_page_connector" | "equipment"
    subkind: str | None
    block_name: str | None
    layer: str
    center_xy: tuple[float, float]
    bbox: tuple[float, float, float, float]
    rotation_deg: float = 0.0
    flow_dir_uv: tuple[float, float] | None = None
    attribs: dict[str, str] = field(default_factory=dict)
    explicit_ports: list[tuple[float, float]] = field(default_factory=list)
    candidate_ports: Sequence[tuple[float, float]] = field(default_factory=list)
    candidate_origin: tuple[float, float] | None = None
    contour_polylines: list[list[tuple[float, float]]] = field(default_factory=list)
    contour_circles: list[tuple[float, float, float]] = field(default_factory=list)  # (cx, cy, r)
    resolved_ports: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class _FlowArrow:
    handle: str
    xy: tuple[float, float]
    dir_uv: tuple[float, float]


class _RoundedCoordinates(dict[float, float]):
    """Reuse exact display rounding on repeated coordinates within one drawing."""

    def __missing__(self, coordinate: float) -> float:
        value = round(coordinate, 4)
        # +0.0 and -0.0 compare equal, but the output must retain the sign.
        if coordinate and len(self) < 8192:
            self[coordinate] = value
        return value


class _RawCurvePiece:
    __slots__ = ("handle", "dxftype", "layer", "linetype", "points", "arc_meta", "poly_group_id", "poly_seg_index")

    def __init__(
        self,
        handle: str,
        dxftype: str,
        layer: str,
        linetype: str,
        points: list[tuple[float, float]],
        arc_meta: _ArcMeta | None = None,
        poly_group_id: int | None = None,
        poly_seg_index: int = 0,
    ) -> None:
        self.handle = handle
        self.dxftype = dxftype
        self.layer = layer
        self.linetype = linetype
        self.points = points
        self.arc_meta = arc_meta
        self.poly_group_id = poly_group_id
        self.poly_seg_index = poly_seg_index


class _ConductorRec:
    __slots__ = (
        "cond_id",
        "orig_group_key",
        "handle",
        "dxftype",
        "layer",
        "linetype",
        "is_signal",
        "points",
        "cum_s",
        "length_mm",
        "aabb",
        "is_closed",
        "node_start",
        "node_end",
        "net_id",
        "explicit_stream_labels",
        "stream_labels",
        "flow_hints",
    )

    def __init__(
        self,
        cond_id: str,
        orig_group_key: str,
        handle: str,
        dxftype: str,
        layer: str,
        linetype: str,
        is_signal: bool,
        points: list[tuple[float, float]],
        cum_s: list[float],
        length_mm: float,
        aabb: tuple[float, float, float, float],
        is_closed: bool,
    ) -> None:
        self.cond_id = cond_id
        self.orig_group_key = orig_group_key
        self.handle = handle
        self.dxftype = dxftype
        self.layer = layer
        self.linetype = linetype
        self.is_signal = is_signal
        self.points = points
        self.cum_s = cum_s
        self.length_mm = length_mm
        self.aabb = aabb
        self.is_closed = is_closed
        self.node_start = ""
        self.node_end = ""
        self.net_id = ""
        self.explicit_stream_labels: list[str] = []
        self.stream_labels: list[str] = []
        self.flow_hints: list[dict[str, Any]] = []


# ---------------------------------------------------------------------------
# Basic Geometry & Text Helpers
# ---------------------------------------------------------------------------


def _ccw_angle_delta(a_from: float, a_to: float) -> float:
    return (a_to - a_from) % tau


def _normalize_uv(dx: float, dy: float) -> tuple[float, float] | None:
    n = hypot(dx, dy)
    if n <= 1e-9:
        return None
    return (dx / n, dy / n)


_RE_DXF_PARA = re.compile(r"\\[Pp]")
_RE_DXF_NBSP = re.compile(r"\\~")
_RE_DXF_STACK = re.compile(r"\\S([^;^#/]*)[#^/]([^;]*);")
_RE_DXF_FMT = re.compile(r"\\[fFhHwWcCtTqQaApP][^;]*;")
_RE_DXF_SWITCH = re.compile(r"\\[OoLlKk]")
_RE_DXF_DIA = re.compile(r"%%c", re.IGNORECASE)
_RE_DXF_PM = re.compile(r"%%p", re.IGNORECASE)
_RE_DXF_DEG = re.compile(r"%%d", re.IGNORECASE)
_RE_DXF_OU = re.compile(r"%%[ou]", re.IGNORECASE)


def _normalize_dxf_text(raw: str) -> str:
    if not raw:
        return ""
    if "\\" not in raw and "%%" not in raw and "{" not in raw and "}" not in raw and "\n" not in raw and "\r" not in raw:
        return raw.strip()
    s = raw.replace("\r\n", "\n").replace("\r", "\n")
    if "\\" in s:
        s = _RE_DXF_PARA.sub("\n", s)
        s = _RE_DXF_NBSP.sub(" ", s)
        s = _RE_DXF_STACK.sub(r"\1/\2", s)
        s = _RE_DXF_FMT.sub("", s)
        s = _RE_DXF_SWITCH.sub("", s)
    if "{" in s or "}" in s:
        s = s.replace("{", "").replace("}", "")
    if "%%" in s:
        s = _RE_DXF_DIA.sub("⌀", s)
        s = _RE_DXF_PM.sub("±", s)
        s = _RE_DXF_DEG.sub("°", s)
        s = _RE_DXF_OU.sub("", s)
    return " ".join(part.strip() for part in s.splitlines() if part.strip()).strip()


@lru_cache(maxsize=256)
def _layer_tokens(layer: str) -> frozenset[str]:
    up = layer.upper().strip()
    return frozenset(tok for tok in re.split(r"[-_./\s]+", up) if tok) | {up}


@lru_cache(maxsize=256)
def _is_sheet_ignore_layer(layer: str) -> bool:
    return bool(_layer_tokens(layer) & _SHEET_IGNORE_LAYERS)


@lru_cache(maxsize=256)
def _is_conductor_ignore_layer(layer: str) -> bool:
    return bool(_layer_tokens(layer) & _CONDUCTOR_ONLY_IGNORE_LAYERS)


@lru_cache(maxsize=256)
def _is_text_ignore_layer(layer: str) -> bool:
    return bool(_layer_tokens(layer) & _TEXT_IGNORE_LAYERS)


@lru_cache(maxsize=256)
def _is_component_layer(layer: str) -> bool:
    return bool(_layer_tokens(layer) & _COMPONENT_LAYER_TOKENS)


def _resolve_linetype(doc: Any, ent: Any, layer: str, layer_lt_cache: dict[str, str] | None = None) -> str:
    fast_ent_lt = getattr(ent, "_linetype", None)
    lt = fast_ent_lt if fast_ent_lt is not None else str(ent.dxf.get("linetype", "BYLAYER") or "BYLAYER").strip().upper()
    if lt in {"BYLAYER", ""}:
        fast_map = getattr(doc, "_fast_layer_lt", None)
        if fast_map is not None:
            return fast_map.get(layer.upper(), "CONTINUOUS")
        lu = layer.upper()
        if layer_lt_cache is not None and lu in layer_lt_cache:
            return layer_lt_cache[lu]
        try:
            if layer in doc.layers:
                lt = str(doc.layers.get(layer).dxf.get("linetype", "CONTINUOUS") or "CONTINUOUS").strip().upper()
            else:
                lt = "CONTINUOUS"
        except Exception:
            lt = "CONTINUOUS"
        if layer_lt_cache is not None:
            layer_lt_cache[lu] = lt
    return lt


@lru_cache(maxsize=256)
def _is_signal_conductor(layer: str, linetype: str) -> bool:
    lu = layer.upper()
    ltu = linetype.upper()
    if any(tok in lu for tok in _SIGNAL_LAYER_SUBSTRS):
        return True
    if any(tok in ltu for tok in _SIGNAL_LINETYPE_SUBSTRS):
        return True
    return False


def _pt_seg_proj(
    px: float,
    py: float,
    ax: float,
    ay: float,
    bx: float,
    by: float,
) -> tuple[float, float, float, float]:
    """Return `(dist, qx, qy, t_clamped_0_1)` from `(px, py)` onto segment `A -> B`."""
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    if l2 <= 1e-18:
        return (hypot(px - ax, py - ay), ax, ay, 0.0)
    t = ((px - ax) * dx + (py - ay) * dy) / l2
    if t < 0.0:
        t = 0.0
    elif t > 1.0:
        t = 1.0
    qx = ax + t * dx
    qy = ay + t * dy
    return (hypot(px - qx, py - qy), qx, qy, t)


def _polyline_cum_s(pts: list[tuple[float, float]]) -> list[float]:
    if len(pts) == 2:
        p0, p1 = pts[0], pts[1]
        return [0.0, hypot(p1[0] - p0[0], p1[1] - p0[1])]
    cum = [0.0]
    acc = 0.0
    for i in range(len(pts) - 1):
        acc += hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1])
        cum.append(acc)
    return cum


def _polyline_aabb(pts: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    if len(pts) == 2:
        (x0, y0), (x1, y1) = pts[0], pts[1]
        return (x0 if x0 <= x1 else x1, y0 if y0 <= y1 else y1, x1 if x0 <= x1 else x0, y1 if y0 <= y1 else y0)
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def _eval_polyline_at_s(
    pts: list[tuple[float, float]],
    cum_s: list[float],
    s_val: float,
) -> tuple[float, float]:
    if not pts:
        return (0.0, 0.0)
    if len(pts) == 2:
        total2 = cum_s[1]
        if s_val <= 0.0 or total2 <= 1e-12:
            return pts[0]
        if s_val >= total2:
            return pts[1]
        r2 = s_val / total2
        p0, p1 = pts[0], pts[1]
        return (p0[0] + r2 * (p1[0] - p0[0]), p0[1] + r2 * (p1[1] - p0[1]))
    if len(pts) == 1 or s_val <= 0.0:
        return pts[0]
    total = cum_s[-1]
    if s_val >= total:
        return pts[-1]
    # Binary search on cum_s
    lo, hi = 0, len(cum_s) - 1
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if cum_s[mid] <= s_val:
            lo = mid
        else:
            hi = mid
    seg_len = cum_s[lo + 1] - cum_s[lo]
    if seg_len <= 1e-12:
        return pts[lo]
    t = (s_val - cum_s[lo]) / seg_len
    return (
        pts[lo][0] + t * (pts[lo + 1][0] - pts[lo][0]),
        pts[lo][1] + t * (pts[lo + 1][1] - pts[lo][1]),
    )


def _eval_polyline_tangent_at_s(
    pts: list[tuple[float, float]],
    cum_s: list[float],
    s_val: float,
) -> tuple[float, float]:
    if len(pts) < 2:
        return (1.0, 0.0)
    total = cum_s[-1]
    s_clamped = min(max(s_val, 0.0), total)
    lo, hi = 0, len(cum_s) - 1
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if cum_s[mid] <= s_clamped:
            lo = mid
        else:
            hi = mid
    if lo >= len(pts) - 1:
        lo = len(pts) - 2
    uv = _normalize_uv(pts[lo + 1][0] - pts[lo][0], pts[lo + 1][1] - pts[lo][1])
    return uv if uv is not None else (1.0, 0.0)


def _slice_polyline(
    pts: list[tuple[float, float]],
    cum_s: list[float],
    s_a: float,
    s_b: float,
) -> list[tuple[float, float]]:
    """Extract exact sub-polyline from arc-length `s_a` to `s_b` (`0 <= s_a < s_b <= total`)."""
    total = cum_s[-1]
    sa = max(0.0, min(s_a, total))
    sb = max(0.0, min(s_b, total))
    if sb - sa <= 1e-7:
        return []
    if len(pts) == 2:
        a = _eval_polyline_at_s(pts, cum_s, sa)
        b = _eval_polyline_at_s(pts, cum_s, sb)
        return [a, b] if hypot(b[0] - a[0], b[1] - a[1]) > 1e-7 else [a]
    out: list[tuple[float, float]] = [_eval_polyline_at_s(pts, cum_s, sa)]
    for idx in range(1, len(pts) - 1):
        sv = cum_s[idx]
        if sa + 1e-6 < sv < sb - 1e-6:
            p = pts[idx]
            if hypot(p[0] - out[-1][0], p[1] - out[-1][1]) > 1e-7:
                out.append(p)
    p_end = _eval_polyline_at_s(pts, cum_s, sb)
    if hypot(p_end[0] - out[-1][0], p_end[1] - out[-1][1]) > 1e-7:
        out.append(p_end)
    return out


# ---------------------------------------------------------------------------
# Curve-Native Primitive Sampling
# ---------------------------------------------------------------------------


def _sample_circular_arc_from_to(
    cx: float,
    cy: float,
    r: float,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    signed_sweep_rad: float,
    *,
    sagitta_tol: float = 0.02,
) -> list[tuple[float, float]]:
    abs_sweep = abs(signed_sweep_rad)
    if r <= 1e-6 or abs_sweep <= 1e-6:
        return [(x1, y1), (x2, y2)]
    cos_arg = max(-1.0, min(1.0, 1.0 - sagitta_tol / max(r, sagitta_tol)))
    max_step = min(radians(4.0), max(radians(0.5), 2.0 * acos(cos_arg)))
    n_steps = max(12, int(ceil(abs_sweep / max_step)))
    ang1 = atan2(y1 - cy, x1 - cx)
    pts: list[tuple[float, float]] = [(x1, y1)]
    for k in range(1, n_steps):
        ang = ang1 + signed_sweep_rad * (k / n_steps)
        px = cx + r * cos(ang)
        py = cy + r * sin(ang)
        if hypot(px - pts[-1][0], py - pts[-1][1]) > 1e-7:
            pts.append((px, py))
    if hypot(x2 - pts[-1][0], y2 - pts[-1][1]) > 1e-7:
        pts.append((x2, y2))
    return pts


def _sample_entity_polylines(ent: Any) -> list[tuple[list[tuple[float, float]], _ArcMeta | None]]:
    """Sample a 2D curve entity (`LINE`, `ARC`, `LWPOLYLINE`, `POLYLINE`, `SPLINE`, `ELLIPSE`) into WCS point sequences."""
    dt = ent.dxftype()
    if dt == "LINE":
        s, e = ent.dxf.start, ent.dxf.end
        x1, y1, x2, y2 = float(s.x), float(s.y), float(e.x), float(e.y)
        if hypot(x2 - x1, y2 - y1) <= 1e-6:
            return []
        return [([(x1, y1), (x2, y2)], None)]

    if dt == "ARC":
        r = float(ent.dxf.get("radius", 0.0) or 0.0)
        if r <= 1e-6:
            return []
        c_ocs = ent.dxf.center
        sa_ocs = radians(float(ent.dxf.get("start_angle", 0.0) or 0.0))
        ea_ocs = radians(float(ent.dxf.get("end_angle", 0.0) or 0.0))
        sweep_ocs = _ccw_angle_delta(sa_ocs, ea_ocs)
        if sweep_ocs <= 1e-6:
            return []
        ocs = ent.ocs()
        ext_z = float(ent.dxf.get("extrusion", (0.0, 0.0, 1.0))[2])
        c_wcs = ocs.to_wcs((float(c_ocs.x), float(c_ocs.y), float(c_ocs.z)))
        p1_wcs = ocs.to_wcs((float(c_ocs.x) + r * cos(sa_ocs), float(c_ocs.y) + r * sin(sa_ocs), float(c_ocs.z)))
        p2_wcs = ocs.to_wcs((float(c_ocs.x) + r * cos(ea_ocs), float(c_ocs.y) + r * sin(ea_ocs), float(c_ocs.z)))
        cx, cy = float(c_wcs.x), float(c_wcs.y)
        x1, y1 = float(p1_wcs.x), float(p1_wcs.y)
        x2, y2 = float(p2_wcs.x), float(p2_wcs.y)
        signed_sweep = -sweep_ocs if ext_z < -0.5 else sweep_ocs
        sa_wcs = atan2(y2 - cy, x2 - cx) % tau if ext_z < -0.5 else atan2(y1 - cy, x1 - cx) % tau
        pts = _sample_circular_arc_from_to(cx, cy, r, x1, y1, x2, y2, signed_sweep)
        meta = _ArcMeta(
            cx=cx,
            cy=cy,
            radius=r,
            start_rad=sa_wcs,
            ccw_sweep_rad=sweep_ocs,
            x1=x1,
            y1=y1,
            x2=x2,
            y2=y2,
        )
        return [(pts, meta)]

    if dt in {"LWPOLYLINE", "POLYLINE"}:
        if dt == "POLYLINE" and (getattr(ent, "is_poly_face_mesh", False) or getattr(ent, "is_polygon_mesh", False)):
            return []
        if dt == "LWPOLYLINE":
            ext_z = float(ent.dxf.get("extrusion", (0.0, 0.0, 1.0))[2])
            if ext_z < -0.5:
                wcs_pts = [(float(v.x), float(v.y)) for v in ent.vertices_in_wcs()]
                raw_bs = [-float(p[2]) for p in ent.get_points("xyb")]
                verts_xyb = [(px, py, bv) for (px, py), bv in zip(wcs_pts, raw_bs)]
            else:
                verts_xyb = [(float(p[0]), float(p[1]), float(p[2])) for p in ent.get_points("xyb")]
            is_closed = bool(ent.closed)
        else:
            ocs = ent.ocs()
            ext_z = float(ent.dxf.get("extrusion", (0.0, 0.0, 1.0))[2])
            b_sign = -1.0 if ext_z < -0.5 else 1.0
            verts_xyb = []
            for v in ent.vertices:
                loc = v.dxf.location
                wpt = ocs.to_wcs((float(loc.x), float(loc.y), float(loc.z)))
                b_raw = float(v.dxf.get("bulge", 0.0) or 0.0)
                verts_xyb.append((float(wpt.x), float(wpt.y), b_sign * b_raw))
            is_closed = bool(ent.is_closed)

        n_v = len(verts_xyb)
        if n_v < 2:
            return []
        seg_count = n_v if (is_closed and n_v >= 3) else (n_v - 1)
        pieces: list[tuple[list[tuple[float, float]], _ArcMeta | None]] = []
        for idx_v in range(seg_count):
            x1, y1, b1 = verts_xyb[idx_v]
            x2, y2, _ = verts_xyb[(idx_v + 1) % n_v]
            if hypot(x2 - x1, y2 - y1) <= 1e-6:
                continue
            if abs(b1) <= 1e-6:
                pieces.append(([(x1, y1), (x2, y2)], None))
            else:
                center, sa, ea, r_val = bulge_to_arc((x1, y1), (x2, y2), b1)
                r = float(r_val)
                cx, cy = float(center.x), float(center.y)
                theta = 4.0 * atan2(abs(b1), 1.0)
                signed_sweep = theta if b1 > 0.0 else -theta
                sa_f = float(sa) % tau
                ccw_sweep = _ccw_angle_delta(sa_f, float(ea))
                if ccw_sweep <= 1e-7:
                    ccw_sweep = min(tau - 1e-6, theta)
                pts = _sample_circular_arc_from_to(cx, cy, r, x1, y1, x2, y2, signed_sweep)
                meta = _ArcMeta(
                    cx=cx,
                    cy=cy,
                    radius=r,
                    start_rad=sa_f,
                    ccw_sweep_rad=ccw_sweep,
                    x1=x1,
                    y1=y1,
                    x2=x2,
                    y2=y2,
                )
                pieces.append((pts, meta))
        return pieces

    if dt in {"SPLINE", "ELLIPSE"}:
        fast_sp = getattr(ent, "sample_spline_xy", None)
        if fast_sp is not None:
            raw_pts = fast_sp(0.25)
        else:
            raw_pts = []
            try:
                raw_pts = [(float(pt.x), float(pt.y)) for pt in ent.flattening(distance=0.25)]
            except Exception:
                raw_pts = []
        if len(raw_pts) < 2:
            try:
                ct = ent.construction_tool()
                raw_pts = [(float(pt.x), float(pt.y)) for pt in ct.approximate(segments=72)]
            except Exception:
                if dt == "SPLINE":
                    fb = list(getattr(ent, "fit_points", ())) or list(getattr(ent, "control_points", ()))
                    raw_pts = [(float(pt[0]), float(pt[1])) for pt in fb]
        dedup: list[tuple[float, float]] = []
        for pt in raw_pts:
            if not dedup or hypot(pt[0] - dedup[-1][0], pt[1] - dedup[-1][1]) > 1e-6:
                dedup.append(pt)
        if len(dedup) < 2:
            return []
        return [(dedup, None)]

    return []


# ---------------------------------------------------------------------------
# Tag & Component Classification Helpers
# ---------------------------------------------------------------------------


_RE_PIPE_SPEC_IN_TAG = re.compile(
    r"(?:^|[-_ /\(])DN\s*\d+\b|^\d+(?:\"|mm)[-/][A-Z]+",
    re.IGNORECASE,
)
_RE_CV_BLK = re.compile(r"(?:^|[-_ ])CV(?:$|[-_ \d])")
_RE_FROM_TO_BLK = re.compile(r"(?:^|[-_])(?:FROM|TO)(?:$|[-_])")
_RE_CANON_ASCII_TAG = re.compile(r"^([A-Z]{1,5}[-_ ])\d+$", re.IGNORECASE)


@lru_cache(maxsize=2048)
def _classify_tag_core_cached(
    t: str,
    b: str,
    has_att: bool,
    explicit_kind: str,
) -> tuple[str | None, str | None]:
    # Standalone pipe/stream line numbers carrying nominal pipe sizes (e.g. "P-101-DN100", "CW-201-DN100")
    # are process stream labels, NEVER component tags!
    if t and not b and not has_att and _RE_PIPE_SPEC_IN_TAG.search(t):
        return (None, None)

    # Check explicit KIND/TYPE attrib first
    if explicit_kind in {"check_valve", "check", "nrv"}:
        return ("check_valve", "check_valve")
    if explicit_kind in {"valve", "control_valve", "gate_valve", "ball_valve", "globe_valve"}:
        return ("valve", explicit_kind)
    if explicit_kind in {"instrument", "transmitter", "gauge", "sensor"}:
        return ("instrument", explicit_kind)
    if explicit_kind in {"off_page_connector", "opc", "connector"}:
        return ("off_page_connector", None)
    if explicit_kind in {"pump", "vessel", "reactor", "tank", "heat_exchanger", "compressor", "column"}:
        return ("equipment", explicit_kind)

    # Check block name patterns
    is_control_valve_blk = any(k in b for k in ("CONTROL_VALVE", "CTRL_VALVE", "FCV", "PCV", "TCV", "LCV", "调节阀"))
    if not is_control_valve_blk and (
        any(k in b for k in ("CHECK", "NRV", "ZHIHUI", "止回", "单向阀", "逆止"))
        or _RE_CV_BLK.search(b) is not None
    ):
        return ("check_valve", "check_valve")

    if not is_control_valve_blk and t and _RE_CHECK_VALVE_TAG.match(t):
        return ("check_valve", "check_valve")

    if t and _RE_OPC_TAG.match(t):
        return ("off_page_connector", None)
    if any(k in b for k in ("OPC", "OFFPAGE", "OFF_PAGE")) or _RE_FROM_TO_BLK.search(b):
        return ("off_page_connector", None)

    if t and _RE_INSTRUMENT_TAG.match(t):
        return ("instrument", None)
    if any(k in b for k in ("INST", "TRANSMITTER", "GAUGE", "SENSOR", "BUBBLE", "仪表")):
        return ("instrument", None)

    if t and _RE_VALVE_TAG.match(t):
        return ("valve", None)
    if any(k in b for k in ("VALVE", "GATE", "GLOBE", "BALL_V", "BUTTERFLY", "XV", "HV", "FV", "PV", "阀")):
        return ("valve", None)

    # Equipment subkinds (prioritize tag prefix if present, else block name)
    for src in (t, b):
        if not src:
            continue
        if _RE_EQUIP_PUMP.match(src):
            return ("equipment", "pump")
        if _RE_EQUIP_REACTOR.match(src):
            return ("equipment", "reactor")
        if _RE_EQUIP_HEX.match(src):
            return ("equipment", "heat_exchanger")
        if _RE_EQUIP_TANK.match(src):
            return ("equipment", "tank")
        if _RE_EQUIP_VESSEL.match(src):
            return ("equipment", "vessel")
        if _RE_EQUIP_OTHER.match(src):
            sub = "compressor" if src.upper().startswith(("C", "K", "COMP", "压缩")) else "equipment"
            return ("equipment", sub)

    if any(k in b for k in ("PUMP", "泵")):
        return ("equipment", "pump")
    return None  # sentinel so tail checks run only on miss


def _classify_tag_or_name(
    tag_text: str,
    block_name: str = "",
    attribs: Mapping[str, str] | None = None,
) -> tuple[str | None, str | None]:
    """Return `(kind, subkind)` from tag text, block name, and attributes, or `(None, None)`."""
    t = tag_text.strip()
    b = block_name.strip().upper()
    att = attribs or {}
    explicit_kind = (att.get("KIND", "") or att.get("TYPE", "") or att.get("CATEGORY", "")).strip().lower() if att else ""
    m_can = _RE_CANON_ASCII_TAG.match(t) if t else None
    t_key = (m_can.group(1).upper() + "1") if m_can is not None else t
    res_c = _classify_tag_core_cached(t_key, b, bool(att), explicit_kind)
    if res_c is not None:
        return res_c
    if any(k in b for k in ("REACTOR", "反应")):
        return ("equipment", "reactor")
    if any(k in b for k in ("EXCHANGER", "HEX", "COOLER", "HEATER", "CONDENSER", "换热", "冷却", "冷凝")):
        return ("equipment", "heat_exchanger")
    if any(k in b for k in ("TANK", "储罐", "贮罐")):
        return ("equipment", "tank")
    if any(k in b for k in ("VESSEL", "DRUM", "SEPARATOR", "容器", "分离器", "缓冲罐")):
        return ("equipment", "vessel")
    if any(k in b for k in ("EQUIP", "COLUMN", "TOWER", "FILTER", "COMPRESSOR")):
        return ("equipment", "equipment")

    return (None, None)


def _is_component_tag_text(txt: str) -> bool:
    kind, _ = _classify_tag_or_name(txt)
    return kind is not None


def _parse_flow_dir_attrib(raw_val: str) -> tuple[float, float] | None:
    s = raw_val.strip().upper()
    if not s:
        return None
    cardinal_map: dict[str, tuple[float, float]] = {
        "E": (1.0, 0.0),
        "EAST": (1.0, 0.0),
        "RIGHT": (1.0, 0.0),
        "+X": (1.0, 0.0),
        "->": (1.0, 0.0),
        "W": (-1.0, 0.0),
        "WEST": (-1.0, 0.0),
        "LEFT": (-1.0, 0.0),
        "-X": (-1.0, 0.0),
        "<-": (-1.0, 0.0),
        "N": (0.0, 1.0),
        "NORTH": (0.0, 1.0),
        "UP": (0.0, 1.0),
        "+Y": (0.0, 1.0),
        "S": (0.0, -1.0),
        "SOUTH": (0.0, -1.0),
        "DOWN": (0.0, -1.0),
        "-Y": (0.0, -1.0),
    }
    if s in cardinal_map:
        return cardinal_map[s]
    nums = re.findall(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?", s)
    if len(nums) >= 2:
        return _normalize_uv(float(nums[0]), float(nums[1]))
    if len(nums) == 1:
        ang = radians(float(nums[0]))
        return (cos(ang), sin(ang))
    return None


def _triangle_apex_info(
    verts3: Sequence[tuple[float, float]],
    pipe_tangent_uv: tuple[float, float] | None = None,
) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float]] | None:
    """For 3 vertices, return `(apex_xy, base_mid_xy, uv_base_to_apex)` handling both acute/isosceles and equilateral triangles."""
    if len(verts3) != 3:
        return None
    opp_lens: list[float] = []
    adj_sums: list[float] = []
    cand_infos: list[tuple[tuple[float, float], tuple[float, float], tuple[float, float]]] = []
    for i in range(3):
        p_a = verts3[i]
        p_b = verts3[(i + 1) % 3]
        p_c = verts3[(i + 2) % 3]
        l_bc = hypot(p_c[0] - p_b[0], p_c[1] - p_b[1])
        l_ab = hypot(p_b[0] - p_a[0], p_b[1] - p_a[1])
        l_ac = hypot(p_c[0] - p_a[0], p_c[1] - p_a[1])
        if min(l_bc, l_ab, l_ac) <= 1e-5:
            return None
        opp_lens.append(l_bc)
        adj_sums.append(abs(l_ab - l_ac) / max(l_ab, l_ac))
        mid_i = (0.5 * (p_b[0] + p_c[0]), 0.5 * (p_b[1] + p_c[1]))
        uv_i = _normalize_uv(p_a[0] - mid_i[0], p_a[1] - mid_i[1])
        if uv_i is None:
            return None
        cand_infos.append(((float(p_a[0]), float(p_a[1])), mid_i, uv_i))

    max_side = max(opp_lens)
    is_equilateral = (max_side - min(opp_lens)) <= 0.04 * max_side and max(adj_sums) <= 0.04
    if is_equilateral:
        if pipe_tangent_uv is not None:
            pt_uv = _normalize_uv(pipe_tangent_uv[0], pipe_tangent_uv[1])
            if pt_uv is not None:
                best_i = max(
                    range(3),
                    key=lambda i: (abs(cand_infos[i][2][0] * pt_uv[0] + cand_infos[i][2][1] * pt_uv[1]), i),
                )
                return cand_infos[best_i]
        # Standard CAD symbol convention: base is orthogonal (horizontal or vertical), so base-to-apex aligns
        # with a cardinal axis (`max(|ux|, |uy|) == 1.0` vs `cos(30°) == 0.866`), breaking exact ties toward `verts3[2]`.
        best_i = max(
            range(3),
            key=lambda i: (round(max(abs(cand_infos[i][2][0]), abs(cand_infos[i][2][1])), 4), i),
        )
        return cand_infos[best_i]

    best_i = min(range(3), key=lambda i: (opp_lens[i] / max(sum(opp_lens), 1e-6)) + 0.8 * adj_sums[i])
    return cand_infos[best_i]


def _triangle_apex_direction(
    verts3: Sequence[tuple[float, float]],
    pipe_tangent_uv: tuple[float, float] | None = None,
) -> tuple[float, float] | None:
    """Return unit 2D flow vector `(ux, uy)` from opposite base midpoint to the triangle apex."""
    info = _triangle_apex_info(verts3, pipe_tangent_uv=pipe_tangent_uv)
    return info[2] if info is not None else None


def _detect_check_valve_geometry_and_dir(
    polylines: list[list[tuple[float, float]]],
    circles: list[tuple[float, float, float]],
) -> tuple[bool, tuple[float, float] | None]:
    """Inspect 2D symbol primitives for check-valve geometry (triangle/arrow + stop bar) and unit flow vector."""
    triangles: list[list[tuple[float, float]]] = []
    segments: list[tuple[float, float, float, float]] = []

    for pl in polylines:
        if len(pl) < 2:
            continue
        is_closed = len(pl) >= 4 and hypot(pl[-1][0] - pl[0][0], pl[-1][1] - pl[0][1]) <= 1e-3
        uniq: list[tuple[float, float]] = []
        for p in (pl[:-1] if is_closed else pl):
            if not uniq or hypot(p[0] - uniq[-1][0], p[1] - uniq[-1][1]) > 1e-3:
                uniq.append(p)
        if is_closed and len(uniq) == 3:
            triangles.append(uniq)
        else:
            for k in range(len(pl) - 1):
                if hypot(pl[k + 1][0] - pl[k][0], pl[k + 1][1] - pl[k][1]) > 1e-4:
                    segments.append((pl[k][0], pl[k][1], pl[k + 1][0], pl[k + 1][1]))

    # Reconstruct 3-line closed triangles if drawn with individual LINEs
    if not triangles and 3 <= len(segments) <= 8:
        adj: dict[int, list[tuple[int, int]]] = defaultdict(list)
        nodes_l: list[tuple[float, float]] = []

        def _nid(px: float, py: float) -> int:
            for idx_n, (nx, ny) in enumerate(nodes_l):
                if hypot(px - nx, py - ny) <= 0.15:
                    return idx_n
            nodes_l.append((px, py))
            return len(nodes_l) - 1

        edge_nodes: list[tuple[int, int, int]] = []
        for s_idx, (x1, y1, x2, y2) in enumerate(segments):
            u, v = _nid(x1, y1), _nid(x2, y2)
            if u != v:
                adj[u].append((v, s_idx))
                adj[v].append((u, s_idx))
                edge_nodes.append((u, v, s_idx))

        used_tri_edges: set[int] = set()
        n_cnt = len(nodes_l)
        for a in range(n_cnt):
            for b, e1 in adj[a]:
                if b <= a:
                    continue
                for c, e2 in adj[b]:
                    if c <= b:
                        continue
                    for d, e3 in adj[c]:
                        if d == a:
                            p_a, p_b, p_c = nodes_l[a], nodes_l[b], nodes_l[c]
                            area2 = abs((p_b[0] - p_a[0]) * (p_c[1] - p_a[1]) - (p_b[1] - p_a[1]) * (p_c[0] - p_a[0]))
                            if area2 > 0.2:
                                triangles.append([p_a, p_b, p_c])
                                used_tri_edges.update({e1, e2, e3})
        if used_tri_edges:
            segments = [seg for idx_s, seg in enumerate(segments) if idx_s not in used_tri_edges]

    # Pattern 1: Triangle + perpendicular stop bar near one vertex (apex)
    for tri in triangles:
        for i in range(3):
            v_apex = tri[i]
            v_b1 = tri[(i + 1) % 3]
            v_b2 = tri[(i + 2) % 3]
            m_base = (0.5 * (v_b1[0] + v_b2[0]), 0.5 * (v_b1[1] + v_b2[1]))
            uv_flow = _normalize_uv(v_apex[0] - m_base[0], v_apex[1] - m_base[1])
            if uv_flow is None:
                continue
            tri_len = hypot(v_apex[0] - m_base[0], v_apex[1] - m_base[1])
            for sx1, sy1, sx2, sy2 in segments:
                uv_bar = _normalize_uv(sx2 - sx1, sy2 - sy1)
                bar_len = hypot(sx2 - sx1, sy2 - sy1)
                if uv_bar is None or bar_len < 0.2 * tri_len:
                    continue
                # Stop bar is roughly perpendicular to flow vector (|dot| <= 0.35) and touches/passes near v_apex
                if abs(uv_flow[0] * uv_bar[0] + uv_flow[1] * uv_bar[1]) <= 0.35:
                    d_apex, _, _, _ = _pt_seg_proj(v_apex[0], v_apex[1], sx1, sy1, sx2, sy2)
                    d_b1, _, _, _ = _pt_seg_proj(v_b1[0], v_b1[1], sx1, sy1, sx2, sy2)
                    d_b2, _, _, _ = _pt_seg_proj(v_b2[0], v_b2[1], sx1, sy1, sx2, sy2)
                    if d_apex <= max(0.8, 0.22 * tri_len) and min(d_b1, d_b2) > 0.45 * tri_len:
                        return (True, uv_flow)

    # Pattern 2: Open V-arrow + perpendicular stop bar at V-tip (or arrow shaft + V-head + stop bar)
    segment_dirs = [_normalize_uv(x2 - x1, y2 - y1) for x1, y1, x2, y2 in segments]
    for i in range(len(segments)):
        ax1, ay1, ax2, ay2 = segments[i]
        x_low, x_high = min(ax1, ax2) - 0.25, max(ax1, ax2) + 0.25
        y_low, y_high = min(ay1, ay2) - 0.25, max(ay1, ay2) + 0.25
        for j in range(i + 1, len(segments)):
            bx1, by1, bx2, by2 = segments[j]
            if not (x_low <= bx1 <= x_high and y_low <= by1 <= y_high) and not (
                x_low <= bx2 <= x_high and y_low <= by2 <= y_high
            ):
                continue
            shared: tuple[tuple[float, float], tuple[float, float], tuple[float, float]] | None = None
            for tip_a, tail_a in (((ax1, ay1), (ax2, ay2)), ((ax2, ay2), (ax1, ay1))):
                for tip_b, tail_b in (((bx1, by1), (bx2, by2)), ((bx2, by2), (bx1, by1))):
                    if hypot(tip_a[0] - tip_b[0], tip_a[1] - tip_b[1]) <= 0.25:
                        shared = (
                            (0.5 * (tip_a[0] + tip_b[0]), 0.5 * (tip_a[1] + tip_b[1])),
                            tail_a,
                            tail_b,
                        )
                        break
                if shared is not None:
                    break
            if shared is None:
                continue
            v_tip, t_a, t_b = shared
            la = hypot(v_tip[0] - t_a[0], v_tip[1] - t_a[1])
            lb = hypot(v_tip[0] - t_b[0], v_tip[1] - t_b[1])
            if min(la, lb) <= 0.5 or max(la, lb) / min(la, lb) > 1.8:
                continue
            m_tail = (0.5 * (t_a[0] + t_b[0]), 0.5 * (t_a[1] + t_b[1]))
            uv_v = _normalize_uv(v_tip[0] - m_tail[0], v_tip[1] - m_tail[1])
            if uv_v is None:
                continue
            # Check for a perpendicular stop bar near v_tip
            for k, (sx1, sy1, sx2, sy2) in enumerate(segments):
                if k == i or k == j:
                    continue
                uv_bar = segment_dirs[k]
                if uv_bar is None:
                    continue
                if abs(uv_v[0] * uv_bar[0] + uv_v[1] * uv_bar[1]) <= 0.35:
                    d_tip, _, _, _ = _pt_seg_proj(v_tip[0], v_tip[1], sx1, sy1, sx2, sy2)
                    if d_tip <= max(0.8, 0.25 * max(la, lb)):
                        return (True, uv_v)

    # Pattern 3: ISA check valve (two parallel end bars + diagonal line + stop circle/dot at downstream end)
    if circles and len(segments) >= 3:
        for cx, cy, cr in circles:
            if cr <= 2.5:
                for sx1, sy1, sx2, sy2 in segments:
                    if hypot(sx2 - sx1, sy2 - sy1) <= 1.0:
                        continue
                    d1 = hypot(cx - sx1, cy - sy1)
                    d2 = hypot(cx - sx2, cy - sy2)
                    if d1 <= 1.5 * max(cr, 0.5) and d2 > 3.0 * max(cr, 0.5):
                        # Circle is at (sx1, sy1); check if there's an end bar at (sx1, sy1)
                        uv_diag = _normalize_uv(sx1 - sx2, sy1 - sy2)
                        if uv_diag is not None:
                            # Project onto horizontal/vertical axis between end bars if present
                            return (True, uv_diag)
                    elif d2 <= 1.5 * max(cr, 0.5) and d1 > 3.0 * max(cr, 0.5):
                        uv_diag = _normalize_uv(sx2 - sx1, sy2 - sy1)
                        if uv_diag is not None:
                            return (True, uv_diag)

    # If caller already knows from tag/block name that it's a check valve and it has a single triangle:
    if len(triangles) == 1:
        tri_info = _triangle_apex_info(triangles[0])
        if tri_info is not None:
            return (False, tri_info[2])

    return (False, None)


def _is_bowtie_valve_polygon(pts: list[tuple[float, float]]) -> bool:
    """Detect classic 4-vertex self-crossing hourglass/bowtie valve contour."""
    if len(pts) < 4:
        return False
    is_closed = hypot(pts[-1][0] - pts[0][0], pts[-1][1] - pts[0][1]) <= 1e-2
    verts = pts[:-1] if is_closed else pts
    if len(verts) != 4:
        return False
    w = max(p[0] for p in verts) - min(p[0] for p in verts)
    h = max(p[1] for p in verts) - min(p[1] for p in verts)
    if min(w, h) < 1.5 or max(w, h) > 45.0:
        return False
    # Opposite edges (v0->v1 and v2->v3) or (v1->v2 and v3->v0) cross near center
    for (a1, a2, b1, b2) in ((verts[0], verts[1], verts[2], verts[3]), (verts[1], verts[2], verts[3], verts[0])):
        dx1, dy1 = a2[0] - a1[0], a2[1] - a1[1]
        dx2, dy2 = b2[0] - b1[0], b2[1] - b1[1]
        denom = dx1 * dy2 - dy1 * dx2
        if abs(denom) > 1e-6:
            rx, ry = b1[0] - a1[0], b1[1] - a1[1]
            t = (rx * dy2 - ry * dx2) / denom
            u = (rx * dy1 - ry * dx1) / denom
            if 0.25 <= t <= 0.75 and 0.25 <= u <= 0.75:
                return True
    return False


# ---------------------------------------------------------------------------
# Sheet Frame Detection
# ---------------------------------------------------------------------------


def _detect_sheet_frame_handles(
    msp: Any,
    sample_cache: dict[str, list[tuple[list[tuple[float, float]], _ArcMeta | None]]] | None = None,
) -> tuple[set[str], list[tuple[float, float, float, float]]]:
    """Identify closed rectangular sheet borders (`width > 180` and `height > 120` enclosing most of drawing)."""
    entity_centers: list[tuple[float, float]] = []
    rect_candidates: list[tuple[str, float, float, float, float]] = []

    for ent in msp:
        dt = ent.dxftype()
        eh = str(ent.dxf.handle).upper()
        layer = str(ent.dxf.get("layer", "0") or "0")
        if _is_sheet_ignore_layer(layer):
            continue
        if dt in {"LWPOLYLINE", "POLYLINE"}:
            if sample_cache is not None:
                pieces = sample_cache.get(eh)
                if pieces is None:
                    pieces = _sample_entity_polylines(ent)
                    sample_cache[eh] = pieces
            else:
                pieces = _sample_entity_polylines(ent)
            if not pieces:
                continue
            pts_all = [pt for piece, _ in pieces for pt in piece]
            xmin, ymin, xmax, ymax = _polyline_aabb(pts_all)
            entity_centers.append((0.5 * (xmin + xmax), 0.5 * (ymin + ymax)))
            is_closed = bool(ent.closed) if dt == "LWPOLYLINE" else bool(ent.is_closed)
            if not is_closed and len(pts_all) >= 4:
                is_closed = hypot(pts_all[-1][0] - pts_all[0][0], pts_all[-1][1] - pts_all[0][1]) <= 1e-2
            has_arc = any(m is not None for _, m in pieces)
            w, h = xmax - xmin, ymax - ymin
            if is_closed and not has_arc and w > 180.0 and h > 120.0:
                # Verify all vertices lie on the rectangle perimeter
                on_perim = all(
                    min(abs(px - xmin), abs(px - xmax), abs(py - ymin), abs(py - ymax)) <= 1.0
                    for px, py in pts_all
                )
                if on_perim:
                    rect_candidates.append((eh, xmin, ymin, xmax, ymax))
        elif dt == "LINE":
            s, e = ent.dxf.start, ent.dxf.end
            entity_centers.append((0.5 * (float(s.x) + float(e.x)), 0.5 * (float(s.y) + float(e.y))))
        elif dt in {"INSERT", "CIRCLE", "ARC", "TEXT", "MTEXT"}:
            try:
                p = ent.dxf.center if dt in {"CIRCLE", "ARC"} else ent.dxf.insert
                entity_centers.append((float(p.x), float(p.y)))
            except Exception:
                pass

    frame_handles: set[str] = set()
    frame_boxes: list[tuple[float, float, float, float]] = []
    if not rect_candidates or not entity_centers:
        return frame_handles, frame_boxes

    total_n = len(entity_centers)
    for eh, xmin, ymin, xmax, ymax in rect_candidates:
        inside = sum(
            1
            for cx, cy in entity_centers
            if (xmin - 5.0) <= cx <= (xmax + 5.0) and (ymin - 5.0) <= cy <= (ymax + 5.0)
        )
        if inside >= max(1, int(0.65 * total_n)):
            frame_handles.add(eh)
            frame_boxes.append((xmin, ymin, xmax, ymax))

    return frame_handles, frame_boxes


# ---------------------------------------------------------------------------
# Component Distance & Port Helpers
# ---------------------------------------------------------------------------


def _dist_point_to_component(px: float, py: float, comp: _ComponentRec) -> float:
    xmin, ymin, xmax, ymax = comp.bbox
    dx = xmin - px if px < xmin else (px - xmax if px > xmax else 0.0)
    dy = ymin - py if py < ymin else (py - ymax if py > ymax else 0.0)
    best = hypot(dx, dy)
    if comp.explicit_ports and best > 0.0:
        for ex, ey in comp.explicit_ports:
            d_ep = hypot(px - ex, py - ey)
            if d_ep < best:
                best = d_ep
    return best


def _separated_row_clusters(
    endpoints: list[tuple[float, float, str, int, int]], snap_tol: float,
) -> dict[int, list[int]] | None:
    """Solve disjoint Y bands whose X-neighbours prove each connected run.

    Split lines can have nearly identical (but unequal) Y coordinates. A
    gap along either axis larger than the radius prevents every cross-gap
    edge. Inside a run every consecutive pair must be within the full 2-D
    tolerance, otherwise a non-adjacent pair could bridge it: use the grid.
    The ordinary union-find makes the latest endpoint the root. Preserve
    that root and input member order for stable node IDs, handles and means.
    """
    rows: dict[float, list[tuple[float, int]]] = defaultdict(list)
    for i, (x, y, _, _, _) in enumerate(endpoints):
        rows[y].append((x, i))
    ys = sorted(rows)
    tol_sq = snap_tol * snap_tol
    groups: dict[int, list[int]] = {}
    start = 0
    while start < len(ys):
        row = rows[ys[start]]
        end = start + 1
        while end < len(ys):
            dy = ys[end] - ys[end - 1]
            if dy * dy > tol_sq:
                break
            row.extend(rows[ys[end]])
            end += 1
        mixed = end != start + 1
        start = end
        row.sort()
        prev, first = row[0]
        group = [first]
        for x, i in row[1:]:
            dx_sq = (x - prev) * (x - prev)
            if dx_sq > tol_sq:
                if len(group) > 1:
                    group.sort()
                groups[group[-1]] = group
                group = [i]
            else:
                if mixed:
                    dy = endpoints[i][1] - endpoints[group[-1]][1]
                    if dx_sq + dy * dy > tol_sq:
                        return None
                group.append(i)
            prev = x
        if len(group) > 1:
            group.sort()
        groups[group[-1]] = group
    return groups


def _sparse_pipe_splits(
    curves: list[_ConductorRec], snap_tol: float,
) -> dict[int, list[float]] | None:
    """Sweep isolated runs and orthogonal branches, or defer to the segment grid.

    Partition by disjoint Y bands, then sweep by X within each band. Two
    curves outside this envelope can neither intersect nor snap. Only accept
    pairs whose boxes prove that no interior crossing is possible. A dense
    band or ambiguous pair sends the *whole* drawing to the general path.
    """
    splits: dict[int, list[float]] = defaultdict(list)
    pad = max(snap_tol, 1e-4)
    bands = sorted((c.aabb[1], i) for i, c in enumerate(curves))
    start = 0
    budget = 4 * len(curves)
    while start < len(bands):
        end = start + 1
        ymax = curves[bands[start][1]].aabb[3]
        while end < len(bands) and bands[end][0] <= ymax + pad:
            y = curves[bands[end][1]].aabb[3]
            if y > ymax:
                ymax = y
            end += 1
        if end == start + 1:
            start = end
            continue
        row = sorted((curves[i].aabb[0], i) for _, i in bands[start:end])
        start = end
        for pos, (_, ia) in enumerate(row):
            a = curves[ia]
            ax0, ay0, ax1, ay1 = a.aabb
            j = pos + 1
            while j < len(row) and row[j][0] <= ax1 + pad:
                budget -= 1
                if budget < 0:
                    return None
                ib = row[j][1]
                j += 1
                b = curves[ib]
                bx0, by0, bx1, by1 = b.aabb
                if by0 > ay1 + pad or ay0 > by1 + pad:
                    continue
                if len(a.points) != 2 or len(b.points) != 2:
                    # Parallel curved runs can have nearby bounding boxes
                    # while all endpoints lie far beyond the other curve.
                    if by0 > ay1 + 1e-4 or ay0 > by1 + 1e-4 or bx0 > ax1 + 1e-4:
                        if (
                            all(y < by0 - snap_tol or y > by1 + snap_tol for _, y in (a.points[0], a.points[-1]))
                            and all(y < ay0 - snap_tol or y > ay1 + snap_tol for _, y in (b.points[0], b.points[-1]))
                        ):
                            continue
                    return None
                # Parallel segments with disjoint interiors cannot need
                # T-splits. End-to-end snaps are handled by node clustering.
                if ay0 == ay1 and by0 == by1 and bx0 >= ax1:
                    continue
                if ax0 == ax1 and bx0 == bx1 and (by0 >= ay1 or ay0 >= by1):
                    continue
                # Only a perpendicular pair touching at a branch endpoint
                # can be handled here. Overlaps and true crosses need the
                # precise intersection, solder and tangency tests below.
                if ay0 == ay1 and bx0 == bx1:
                    h, v, ih, iv = a, b, ia, ib
                elif by0 == by1 and ax0 == ax1:
                    h, v, ih, iv = b, a, ib, ia
                else:
                    return None
                hx0, hy, hx1, _ = h.aabb
                vx, vy0, _, vy1 = v.aabb
                if hy != vy0 and hy != vy1 and vx != hx0 and vx != hx1:
                    return None
                # Use the same projection and strict interior thresholds as
                # the general path, including reversed segments.
                for target, idx, px, py in ((h, ih, vx, hy), (v, iv, vx, hy)):
                    (x0, y0), (x1, y1) = target.points
                    if target.length_mm <= 2.0 * snap_tol:
                        continue
                    if (px - x0) ** 2 + (py - y0) ** 2 <= snap_tol * snap_tol:
                        continue
                    if (px - x1) ** 2 + (py - y1) ** 2 <= snap_tol * snap_tol:
                        continue
                    d, _, _, t = _pt_seg_proj(px, py, x0, y0, x1, y1)
                    s = t * target.length_mm
                    if d <= snap_tol and s > snap_tol and target.length_mm - s > snap_tol:
                        splits[idx].append(s)
    return splits


def _extract_solid_triangle_arrow(ent: Any) -> tuple[tuple[float, float], tuple[float, float]] | None:
    """If `SOLID` entity is a small arrow triangle (`<= 16 mm`), return `(tip_xy, dir_uv)`."""
    pts_raw = []
    for attr in ("vtx0", "vtx1", "vtx2", "vtx3"):
        if ent.dxf.hasattr(attr):
            v = getattr(ent.dxf, attr)
            pts_raw.append((float(v.x), float(v.y)))
    uniq: list[tuple[float, float]] = []
    for p in pts_raw:
        if not any(hypot(p[0] - q[0], p[1] - q[1]) <= 1e-4 for q in uniq):
            uniq.append(p)
    if len(uniq) != 3:
        return None
    w = max(p[0] for p in uniq) - min(p[0] for p in uniq)
    h = max(p[1] for p in uniq) - min(p[1] for p in uniq)
    if max(w, h) > 16.0 or max(w, h) <= 0.3:
        return None
    tri = _triangle_apex_info(uniq)
    if tri is None:
        return None
    return (tri[0], tri[2])


# ---------------------------------------------------------------------------
# Main Extraction Engine
# ---------------------------------------------------------------------------


class _IdentityOCS:
    __slots__ = ()

    @staticmethod
    def to_wcs(pt: Sequence[float]) -> _FastVec3:
        return _FastVec3(float(pt[0]), float(pt[1]), float(pt[2]) if len(pt) > 2 else 0.0)


_IDENTITY_OCS = _IdentityOCS()


@lru_cache(maxsize=128)
def _cached_fit_spline_xy(
    fit: tuple[tuple[float, float, float], ...], distance: float
) -> tuple[tuple[float, float], ...]:
    # Use the same world coordinates as ezdxf. Both rounding and translating
    # a fitted curve can move a sample across the snapping threshold.
    bs = fit_points_to_cad_cv(fit)
    sampled = _fit_base_segments(bs, distance)
    if sampled is not None:
        return sampled
    return tuple((float(pt.x), float(pt.y)) for pt in bs.flattening(distance=distance))


def _fit_base_segments(bs: BSpline, distance: float) -> tuple[tuple[float, float], ...] | None:
    """Use ezdxf's four initial chords only if none requires adaptive refinement."""
    knots = tuple(dict.fromkeys(bs.knots()))
    if not knots or knots[0] != 0.0 or knots[-1] != 1.0:
        return None
    evaluate = bs.evaluator.point
    t = knots[0]
    start = evaluate(t)
    points = [(start.x, start.y)]
    for stop in knots[1:]:
        step = (stop - t) / 4.0
        # On a normalized knot span the endpoint comparison in flattening()
        # snaps within 1e-8 + 1e-5 * abs(stop). With a larger step only the
        # fourth addition can be close. Delegate tiny spans and all ambiguity.
        if not (step > 2e-5 and stop <= 1.0):
            return None
        for i in range(4):
            next_t = stop if i == 3 else t + step
            end = evaluate(next_t)
            mid = evaluate((t + next_t) * 0.5)
            try:
                if not distance_point_line_3d(mid, start, end) < distance:
                    return None
            except ZeroDivisionError:
                return None
            points.append((end.x, end.y))
            start, t = end, next_t
    return tuple(points)


_DEFAULT_EXTRUSION = (0.0, 0.0, 1.0)
_N_ELLIPSE_CIRCLE_SEGS = 64
_UNIT_CIRCLE_64: tuple[tuple[float, float], ...] = tuple(
    (
        0.0 if abs(c := cos(2.0 * pi * k / _N_ELLIPSE_CIRCLE_SEGS)) < 1e-15 else c,
        0.0 if abs(s := sin(2.0 * pi * k / _N_ELLIPSE_CIRCLE_SEGS)) < 1e-15 else s,
    )
    for k in range(_N_ELLIPSE_CIRCLE_SEGS)
) + ((1.0, 0.0),)


class _FastEnt:
    """Lightweight WCS DXF entity for zero-overhead ASCII P&ID loading (`ent.dxf` aliases `self`)."""

    __slots__ = (
        "_dxftype",
        "handle",
        "_layer",
        "_linetype",
        "start",
        "end",
        "center",
        "insert",
        "location",
        "closed",
        "_xyb",
        "_radius",
        "_start_angle",
        "_end_angle",
        "_name",
        "_tag",
        "_xscale",
        "_yscale",
        "_rotation",
        "_text",
        "_height",
        "_spline_degree",
        "_spline_knots",
        "_spline_ctrl",
        "_spline_fit",
        "_attribs_follow",
        "attribs",
    )

    def __init__(self, dxftype: str, handle: str, layer: str, linetype: str) -> None:
        self._dxftype = dxftype
        self.handle = handle
        self._layer = layer
        self._linetype = linetype
        self.start: _FastVec3 | None = None
        self.end: _FastVec3 | None = None
        self.center: _FastVec3 | None = None
        self.insert: _FastVec3 | None = None
        self.location: _FastVec3 | None = None
        self.closed = False
        self._xyb: list[tuple[float, float, float]] | None = None
        self._radius = 0.0
        self._start_angle = 0.0
        self._end_angle = 0.0
        self._name = ""
        self._tag = ""
        self._xscale = 1.0
        self._yscale = 1.0
        self._rotation = 0.0
        self._text = ""
        self._height = 2.5
        self._spline_degree = 3
        self._spline_knots: list[float] | None = None
        self._spline_ctrl: list[tuple[float, float, float]] | None = None
        self._spline_fit: list[tuple[float, float, float]] | None = None
        self._attribs_follow = False
        self.attribs: tuple[Any, ...] = ()

    @property
    def dxf(self) -> _FastEnt:
        return self

    @property
    def tag(self) -> str:
        return self._tag

    @property
    def text(self) -> str:
        return self._text

    def dxftype(self) -> str:
        return self._dxftype

    def get(self, key: str, default: Any = None) -> Any:
        if key == "layer":
            return self._layer
        if key == "linetype":
            return self._linetype
        if key == "extrusion":
            return _DEFAULT_EXTRUSION
        if key == "radius":
            return self._radius
        if key == "start_angle":
            return self._start_angle
        if key == "end_angle":
            return self._end_angle
        if key == "name":
            return self._name
        if key == "tag":
            return self._tag
        if key == "xscale":
            return self._xscale
        if key == "yscale":
            return self._yscale
        if key == "rotation":
            return self._rotation
        if key == "text":
            return self._text
        if key == "height":
            return self._height
        if key in {"halign", "valign"}:
            return 0
        if key == "handle":
            return self.handle
        return default

    def hasattr(self, key: str) -> bool:
        return getattr(self, key, None) is not None

    def ocs(self) -> _IdentityOCS:
        return _IDENTITY_OCS

    def get_points(self, fmt: str = "xyb") -> list[tuple[float, float, float]]:
        return self._xyb or []

    def get_placement(self) -> tuple[str, _FastVec3 | None, None]:
        return ("LEFT", self.insert, None)

    def sample_spline_xy(self, distance: float = 0.25) -> list[tuple[float, float]]:
        if self._spline_ctrl and len(self._spline_ctrl) >= 2:
            bs = BSpline(self._spline_ctrl, order=self._spline_degree + 1, knots=self._spline_knots or None)
            return [(float(pt.x), float(pt.y)) for pt in bs.flattening(distance=distance)]
        if self._spline_fit and len(self._spline_fit) >= 2:
            return list(_cached_fit_spline_xy(tuple(self._spline_fit), distance))
        return []

    def flattening(self, distance: float = 0.25) -> Any:
        if self._spline_ctrl and len(self._spline_ctrl) >= 2:
            bs = BSpline(self._spline_ctrl, order=self._spline_degree + 1, knots=self._spline_knots or None)
            return bs.flattening(distance=distance)
        if self._spline_fit and len(self._spline_fit) >= 2:
            bs = fit_points_to_cad_cv(self._spline_fit)
            return bs.flattening(distance=distance)
        return ()


class _FastDxfDoc:
    __slots__ = ("_msp", "blocks", "layers", "_fast_layer_lt", "_netlist")

    def __init__(
        self,
        msp_ents: list[_FastEnt],
        blocks_map: dict[str, list[_FastEnt]],
        layer_lt: dict[str, str],
    ) -> None:
        self._msp = msp_ents
        self.blocks = blocks_map
        self.layers = layer_lt
        self._fast_layer_lt = layer_lt
        self._netlist: tuple[float, bytes] | None = None

    def modelspace(self) -> list[_FastEnt]:
        return self._msp


_FAST_MSP_TYPES = frozenset({"LINE", "ARC", "CIRCLE", "LWPOLYLINE", "SPLINE", "INSERT", "TEXT"})
_FAST_BLK_TYPES = frozenset({"LINE", "ARC", "CIRCLE", "LWPOLYLINE", "SPLINE", "TEXT", "POINT"})


def _flat_entity_patterns(eol: str) -> tuple[Any, ...]:
    """Match complete, planar writer records without materializing every group-code pair."""

    def entity(kind: str, fields: str) -> Any:
        header = f"  0\n{kind}\n  5\n([A-Fa-f0-9]+)\n330\n[A-Fa-f0-9]+\n100\nAcDbEntity\n  8\n([^\\r\\n]+)\n"
        return re.compile((header + fields).replace("\n", eol)).match

    point = " 10\n([^\\r\\n]+)\n 20\n([^\\r\\n]+)\n 30\n0\\.0\n"
    text = "100\nAcDbText\n" + point + " 40\n([^\\r\\n]+)\n  1\n([^\\r\\n]*)\n100\n"
    return (
        entity(
            "LINE",
            "(?:  6\n([^\\r\\n]+)\n)?100\nAcDbLine\n" + point
            + " 11\n([^\\r\\n]+)\n 21\n([^\\r\\n]+)\n 31\n0\\.0\n",
        ),
        entity(
            "INSERT",
            "100\nAcDbBlockReference\n(?: 66\n(1)\n)?  2\n([^\\r\\n]+)\n" + point
            + "(?: 41\n([^\\r\\n]+)\n)?(?: 42\n([^\\r\\n]+)\n)?(?: 50\n([^\\r\\n]+)\n)?",
        ),
        entity("ATTRIB", text + "AcDbAttribute\n  2\n([^\\r\\n]+)\n 70\n0\n"),
        entity("SEQEND", ""),
        entity("TEXT", text + "AcDbText\n"),
    )


_FLAT_ENTITY_PATTERNS = {eol: _flat_entity_patterns(eol) for eol in ("\n", "\r\n")}


def _flat_entity_prefix(source: str) -> tuple[str, list[_FastEnt], set[str]]:
    """Consume only a contiguous prefix of simple ENTITIES records.

    Each anchored match must stop exactly at a group 0 boundary. Extra
    fields (e.g. arrays, paper space, alignment, OCS) return the *whole*
    current entity to the general parser, including any attached ATTRIBs.
    """
    eol = "\r\n" if "\r\n" in source else "\n"
    marker = eol.join(("  0", "ENDSEC", "  0", "SECTION", "  2", "ENTITIES", ""))
    begin = source.find(marker)
    if begin < 0 or (begin and source[begin - 1] != "\n") or len(source[:begin].splitlines()) % 2:
        return source, [], set()
    start = pos = begin + len(marker)
    line, insert, attrib, seqend, text = _FLAT_ENTITY_PATTERNS[eol]
    boundary = "  0" + eol
    prefix_size = len(boundary)
    prefix_limit = len(source) - prefix_size
    entities: list[_FastEnt] = []
    block_names: set[str] = set()
    while pos < prefix_limit:
        first = source[pos + prefix_size]
        if first == "L" and (m := line(source, pos)):
            handle, layer, lt, x, y, x2, y2 = m.groups()
            ent = _FastEnt("LINE", handle.upper(), layer.strip() or "0", (lt or "").strip().upper() or "BYLAYER")
            ent.start = _FastVec3(float(x), float(y))
            ent.end = _FastVec3(float(x2), float(y2))
        elif first == "I" and (m := insert(source, pos)):
            handle, layer, follows, name, x, y, sx, sy, rotation = m.groups()
            ent = _FastEnt("INSERT", handle.upper(), layer.strip() or "0", "BYLAYER")
            ent.insert = _FastVec3(float(x), float(y))
            ent._name = name.strip()
            if sx:
                ent._xscale = float(sx)
            if sy:
                ent._yscale = float(sy)
            if rotation:
                ent._rotation = float(rotation)
            if abs(ent._xscale) <= 1e-6 or abs(ent._yscale) <= 1e-6:
                break
            if follows:
                attrs = []
                while (att := attrib(source, m.end())) is not None:
                    ah, al, ax, ay, height, value, key = att.groups()
                    sub = _FastEnt("ATTRIB", ah.upper(), al.strip() or "0", "BYLAYER")
                    sub.insert = _FastVec3(float(ax), float(ay))
                    sub._height = float(height)
                    sub._text = value
                    sub._tag = key.strip()
                    attrs.append(sub)
                    m = att
                m = seqend(source, m.end())
                if m is None:
                    break
                ent._attribs_follow = True
                ent.attribs = tuple(attrs)
        elif first == "T" and (m := text(source, pos)):
            handle, layer, x, y, height, value = m.groups()
            ent = _FastEnt("TEXT", handle.upper(), layer.strip() or "0", "BYLAYER")
            ent.insert = _FastVec3(float(x), float(y))
            ent._height = float(height)
            ent._text = value
        else:
            break
        stop = m.end()
        if not source.startswith(boundary, stop):
            break
        if first == "I":
            block_names.add(ent._name.upper())
        entities.append(ent)
        pos = stop
    remaining = source[:start] + source[pos:] if pos > start else source
    return remaining, entities, block_names


def _build_fast_ent_slice(
    etype: str,
    codes_s: list[str],
    vals_raw: list[str],
    i_start: int,
    i_end: int,
    *,
    in_block: bool = False,
) -> _FastEnt | None:
    if etype != "ATTRIB":
        allowed = _FAST_BLK_TYPES if in_block else _FAST_MSP_TYPES
        if etype not in allowed:
            return None

    handle = ""
    layer = "0"
    linetype = "BYLAYER"
    x1 = y1 = x2 = y2 = 0.0
    radius = 0.0
    sa_deg = ea_deg = 0.0
    bname = ""
    xscale = yscale = 1.0
    rot_deg = 0.0
    txt_s = ""
    height = 2.5
    flags = 0
    degree = 3
    knot_tolerance: float | None = None
    attribs_follow = False
    xyb_list: list[list[float]] | None = [] if etype == "LWPOLYLINE" else None
    knots: list[float] | None = [] if etype == "SPLINE" else None
    ctrl_pts: list[list[float]] | None = [] if etype == "SPLINE" else None
    fit_pts: list[list[float]] | None = [] if etype == "SPLINE" else None

    for k_i in range(i_start, i_end):
        code = codes_s[k_i]
        raw_v = vals_raw[k_i]
        if code == "5":
            handle = raw_v.strip().upper()
        elif code == "8":
            layer = raw_v.strip() or "0"
        elif code == "6":
            linetype = raw_v.strip().upper() or "BYLAYER"
        elif code == "10":
            fv = float(raw_v)
            if xyb_list is not None:
                xyb_list.append([fv, 0.0, 0.0])
            elif ctrl_pts is not None:
                ctrl_pts.append([fv, 0.0, 0.0])
            else:
                x1 = fv
        elif code == "20":
            fv = float(raw_v)
            if xyb_list is not None:
                if xyb_list:
                    xyb_list[-1][1] = fv
            elif ctrl_pts is not None:
                if ctrl_pts:
                    ctrl_pts[-1][1] = fv
            else:
                y1 = fv
        elif code == "30":
            if etype == "SPLINE" and float(raw_v) != 0.0:
                return None
            if etype != "ATTRIB" and raw_v != "0.0" and raw_v != "0" and abs(float(raw_v)) > 1e-4:
                return None
        elif code == "11":
            fv = float(raw_v)
            if fit_pts is not None:
                fit_pts.append([fv, 0.0, 0.0])
            elif etype not in {"TEXT", "ATTRIB"}:
                x2 = fv
        elif code == "21":
            fv = float(raw_v)
            if fit_pts is not None:
                if fit_pts:
                    fit_pts[-1][1] = fv
            elif etype not in {"TEXT", "ATTRIB"}:
                y2 = fv
        elif code == "31":
            if etype == "SPLINE" and float(raw_v) != 0.0:
                return None
            if etype != "ATTRIB" and raw_v != "0.0" and raw_v != "0" and abs(float(raw_v)) > 1e-4:
                return None
        elif code == "42":
            if xyb_list is not None and xyb_list:
                xyb_list[-1][2] = float(raw_v)
            elif etype == "INSERT":
                yscale = float(raw_v)
            elif etype == "SPLINE":
                knot_tolerance = float(raw_v)
        elif code == "40":
            fv = float(raw_v)
            if knots is not None:
                knots.append(fv)
            elif etype in {"TEXT", "ATTRIB"}:
                height = fv
            elif etype in {"CIRCLE", "ARC"}:
                radius = fv
        elif code == "41":
            if etype == "INSERT":
                xscale = float(raw_v)
            elif etype == "SPLINE" and float(raw_v) != 1.0:
                return None
        elif code == "50":
            fv = float(raw_v)
            if etype == "ARC":
                sa_deg = fv
            else:
                rot_deg = fv
        elif code == "51":
            ea_deg = float(raw_v)
        elif code == "2":
            bname = raw_v.strip()
        elif code == "1":
            txt_s = raw_v
        elif code in {"3", "101"} and etype == "ATTRIB":
            # Embedded MTEXT / multi-chunk attribute -> fall back cleanly to ezdxf
            return None
        elif code == "70":
            iv = int(raw_v)
            if etype == "INSERT" and iv > 1:
                return None
            flags = iv
        elif code == "71":
            iv = int(raw_v)
            if etype == "INSERT" and iv > 1:
                return None
            if etype == "SPLINE":
                degree = iv
        elif code in {"72", "73"}:
            if etype == "TEXT" and int(raw_v) != 0:
                return None
        elif code == "66":
            if etype == "INSERT":
                iv_att = int(raw_v)
                if iv_att not in (0, 1):
                    return None
                attribs_follow = iv_att == 1
        elif code in {"210", "220"}:
            if etype != "ATTRIB" and abs(float(raw_v)) > 1e-4:
                return None
        elif code == "230":
            if etype != "ATTRIB" and float(raw_v) < 0.999:
                return None
        elif code in {"12", "13", "22", "23", "32", "33"} and etype == "SPLINE":
            return None

    ent = _FastEnt(etype, handle, layer, linetype)
    if etype == "LINE":
        ent.start = _FastVec3(x1, y1)
        ent.end = _FastVec3(x2, y2)
    elif etype == "CIRCLE":
        ent.center = _FastVec3(x1, y1)
        ent._radius = radius
    elif etype == "POINT":
        ent.location = _FastVec3(x1, y1)
    elif etype == "ARC":
        ent.center = _FastVec3(x1, y1)
        ent._radius = radius
        ent._start_angle = sa_deg
        ent._end_angle = ea_deg
    elif etype == "LWPOLYLINE":
        ent.closed = bool(flags & 1)
        ent._xyb = [(p[0], p[1], p[2]) for p in (xyb_list or ())]
    elif etype == "SPLINE":
        if (flags & (1 | 2 | 4)) or (not ctrl_pts and degree != 3):
            return None
        if ctrl_pts and knots:
            # Spline.construction_tool() rounds control knots using group 42
            # before flattening. Fit-point splines do not use these knots.
            try:
                from ezdxf.entities.spline import Spline, round_knots

                if knot_tolerance is None:
                    knot_tolerance = Spline.DXFATTRIBS.get("knot_tolerance").default
                knots = round_knots(knots, knot_tolerance)
            except (ImportError, AttributeError, TypeError, ValueError, OverflowError):
                return None
        ent._spline_degree = degree
        ent._spline_knots = knots
        ent._spline_ctrl = [(p[0], p[1], p[2]) for p in ctrl_pts] if ctrl_pts else None
        ent._spline_fit = [(p[0], p[1], p[2]) for p in fit_pts] if fit_pts else None
    elif etype == "INSERT":
        if abs(xscale) <= 1e-6 or abs(yscale) <= 1e-6:
            return None
        ent.insert = _FastVec3(x1, y1)
        ent._name = bname
        ent._xscale = xscale
        ent._yscale = yscale
        ent._rotation = rot_deg
        ent._attribs_follow = attribs_follow
    elif etype == "TEXT":
        ent.insert = _FastVec3(x1, y1)
        ent._text = txt_s
        ent._height = height
        ent._rotation = rot_deg
    elif etype == "ATTRIB":
        ent.insert = _FastVec3(x1, y1)
        ent._tag = bname
        ent._text = txt_s
        ent._height = height
        ent._rotation = rot_deg
    return ent


_FAST_DXF_FILE_CACHE: dict[tuple[str, bytes], _FastDxfDoc] = {}
_FAST_DXF_FILE_LOCK = Lock()
_FAST_DXF_FILE_LIMIT = 8


def _try_fast_load_ascii_pid_dxf(dxf_path: str | Path) -> _FastDxfDoc | None:
    """Single-pass ASCII DXF loader avoiding per-tag generator/tuple overhead; returns `None` to fall back to `ezdxf`."""
    p = Path(dxf_path)
    try:
        st = p.stat()
    except OSError:
        return None
    if st.st_size > 16 * 1024 * 1024 or st.st_size == 0:
        return None
    try:
        with p.open("rb") as stream:
            raw_bytes = stream.read(st.st_size + 1)
    except OSError:
        return None
    if len(raw_bytes) != st.st_size or raw_bytes.startswith(b"AutoCAD Binary DXF"):
        return None
    # CAD editors can replace a file while preserving both its size and mtime.
    # Key the parsed data by the very bytes we are about to decode.
    cache_key = (str(p.absolute()), sha256(raw_bytes).digest())
    with _FAST_DXF_FILE_LOCK:
        cached_doc = _FAST_DXF_FILE_CACHE.get(cache_key)
    if cached_doc is not None:
        return cached_doc
    try:
        raw_text = raw_bytes.decode("utf-8-sig")
        raw_text, msp_ents, used_blocks = _flat_entity_prefix(raw_text)
    except ValueError:
        return None

    raw_lines = raw_text.splitlines()
    n_lines = len(raw_lines)
    if n_lines < 4 or n_lines % 2:
        return None
    codes_s = list(map(str.strip, raw_lines[0::2]))
    vals_raw = raw_lines[1::2]
    n_pairs = min(len(codes_s), len(vals_raw))

    layer_lt: dict[str, str] = {"0": "CONTINUOUS"}
    raw_blocks: dict[str, tuple[int, float, float, list[tuple[str, int, int]]]] = {}
    auto_handle_seq = 1

    idx = 0
    try:
        while idx < n_pairs:
            c0 = codes_s[idx]
            v0 = vals_raw[idx].strip()
            idx += 1
            if c0 == "0" and v0 == "EOF":
                break
            if c0 != "0" or v0 != "SECTION" or idx >= n_pairs:
                continue
            sec_c = codes_s[idx]
            sec_name = vals_raw[idx].strip().upper()
            idx += 1
            if sec_c != "2":
                return None

            if sec_name not in {"TABLES", "BLOCKS", "ENTITIES"}:
                while idx < n_pairs:
                    if codes_s[idx] == "0" and vals_raw[idx].strip() == "ENDSEC":
                        idx += 1
                        break
                    idx += 1
                continue

            if sec_name == "TABLES":
                while idx < n_pairs:
                    tc = codes_s[idx]
                    tv = vals_raw[idx].strip()
                    idx += 1
                    if tc == "0" and tv == "ENDSEC":
                        break
                    if tc == "0" and tv == "TABLE" and idx < n_pairs:
                        tnc = codes_s[idx]
                        tnv = vals_raw[idx].strip().upper()
                        idx += 1
                        if tnc == "2" and tnv == "LAYER":
                            cur_lname = ""
                            cur_lt = "CONTINUOUS"
                            in_lyr = False
                            while idx < n_pairs:
                                lc = codes_s[idx]
                                lv = vals_raw[idx].strip()
                                idx += 1
                                if lc == "0":
                                    if in_lyr and cur_lname:
                                        layer_lt[cur_lname.upper()] = cur_lt or "CONTINUOUS"
                                    if lv == "ENDTAB":
                                        break
                                    in_lyr = lv == "LAYER"
                                    cur_lname = ""
                                    cur_lt = "CONTINUOUS"
                                elif in_lyr:
                                    if lc == "2":
                                        cur_lname = lv
                                    elif lc == "6":
                                        cur_lt = lv.upper()
                        else:
                            while idx < n_pairs:
                                if codes_s[idx] == "0" and vals_raw[idx].strip() == "ENDTAB":
                                    idx += 1
                                    break
                                idx += 1

            elif sec_name == "BLOCKS":
                while idx < n_pairs:
                    bc = codes_s[idx]
                    bv = vals_raw[idx].strip()
                    idx += 1
                    if bc == "0" and bv == "ENDSEC":
                        break
                    if bc == "0" and bv == "BLOCK":
                        bname = ""
                        bflags = 0
                        bx = by = 0.0
                        while idx < n_pairs and codes_s[idx] != "0":
                            hc = codes_s[idx]
                            hv = vals_raw[idx].strip()
                            idx += 1
                            if hc == "2":
                                bname = hv
                            elif hc == "70":
                                bflags = int(hv)
                            elif hc == "10":
                                bx = float(hv)
                            elif hc == "20":
                                by = float(hv)
                        b_up = bname.upper()
                        if not b_up or b_up.startswith(("*MODEL_SPACE", "*PAPER_SPACE")):
                            while idx < n_pairs:
                                if codes_s[idx] == "0" and vals_raw[idx].strip() == "ENDBLK":
                                    idx += 1
                                    break
                                idx += 1
                        else:
                            b_ents_raw: list[tuple[str, int, int]] = []
                            while idx < n_pairs:
                                ec = codes_s[idx]
                                ev = vals_raw[idx].strip()
                                idx += 1
                                if ec != "0":
                                    continue
                                if ev == "ENDBLK":
                                    break
                                e_start = idx
                                while idx < n_pairs and codes_s[idx] != "0":
                                    idx += 1
                                b_ents_raw.append((ev.upper(), e_start, idx))
                            raw_blocks[b_up] = (bflags, bx, by, b_ents_raw)

            elif sec_name == "ENTITIES":
                has_layout_tags = "67" in codes_s
                while idx < n_pairs:
                    ec = codes_s[idx]
                    ev = vals_raw[idx].strip()
                    idx += 1
                    if ec != "0":
                        continue
                    if ev == "ENDSEC":
                        break
                    etype = ev.upper()
                    if etype in {"ATTRIB", "SEQEND"}:
                        return None
                    e_start = idx
                    idx = codes_s.index("0", idx)
                    if has_layout_tags and any(
                        codes_s[j] == "67" and vals_raw[j].strip() == "1" for j in range(e_start, idx)
                    ):
                        has_attribs_66 = etype == "INSERT" and any(
                            codes_s[j] == "66" and vals_raw[j].strip() not in {"0", ""} for j in range(e_start, idx)
                        )
                        if has_attribs_66:
                            saw_seqend = False
                            while idx < n_pairs:
                                if codes_s[idx] == "0":
                                    sub_t = vals_raw[idx].strip().upper()
                                    idx += 1
                                    while idx < n_pairs and codes_s[idx] != "0":
                                        idx += 1
                                    if sub_t == "SEQEND":
                                        saw_seqend = True
                                        break
                                    if sub_t != "ATTRIB":
                                        return None
                                else:
                                    idx += 1
                            if not saw_seqend:
                                return None
                        continue
                    f_ent = _build_fast_ent_slice(etype, codes_s, vals_raw, e_start, idx, in_block=False)
                    if f_ent is None:
                        return None
                    if not f_ent.handle:
                        f_ent.handle = f"FAST_{auto_handle_seq:X}"
                        auto_handle_seq += 1
                    if etype == "INSERT":
                        if f_ent._attribs_follow:
                            att_list: list[_FastEnt] = []
                            saw_seqend = False
                            while idx < n_pairs:
                                if codes_s[idx] != "0":
                                    return None
                                sub_t = vals_raw[idx].strip().upper()
                                idx += 1
                                sub_start = idx
                                idx = codes_s.index("0", idx)
                                if sub_t == "SEQEND":
                                    saw_seqend = True
                                    break
                                if sub_t != "ATTRIB":
                                    return None
                                att_ent = _build_fast_ent_slice("ATTRIB", codes_s, vals_raw, sub_start, idx, in_block=False)
                                if att_ent is None:
                                    return None
                                if not att_ent.handle:
                                    att_ent.handle = f"FAST_{auto_handle_seq:X}"
                                    auto_handle_seq += 1
                                att_list.append(att_ent)
                            if not saw_seqend:
                                return None
                            f_ent.attribs = tuple(att_list)
                        used_blocks.add(f_ent._name.upper())
                    msp_ents.append(f_ent)
    except (ValueError, IndexError):
        return None

    blocks_compiled: dict[str, list[_FastEnt]] = {}
    for b_up in used_blocks:
        if b_up.startswith(("*D", "*X")) or any(
            k in b_up for k in ("TITLE", "BORDER", "FRAME", "LEGEND", "TABLE", "标题栏", "图框")
        ):
            continue
        b_info = raw_blocks.get(b_up)
        if b_info is None:
            return None
        bflags, bx, by, b_ents_raw = b_info
        if (bflags & 36) != 0 or abs(bx) > 1e-6 or abs(by) > 1e-6:
            return None
        compiled_list: list[_FastEnt] = []
        for be_type, bs_i, be_i in b_ents_raw:
            if be_type == "ATTDEF":
                continue
            try:
                be_obj = _build_fast_ent_slice(be_type, codes_s, vals_raw, bs_i, be_i, in_block=True)
            except (ValueError, IndexError):
                return None
            if be_obj is None:
                return None
            compiled_list.append(be_obj)
        blocks_compiled[b_up] = compiled_list

    fast_doc = _FastDxfDoc(msp_ents, blocks_compiled, layer_lt)
    # A concurrent parse may have published this digest during the file read.
    # Keep parsing outside the lock and publish one complete snapshot atomically.
    with _FAST_DXF_FILE_LOCK:
        existing = _FAST_DXF_FILE_CACHE.get(cache_key)
        if existing is not None:
            return existing
        if len(_FAST_DXF_FILE_CACHE) >= _FAST_DXF_FILE_LIMIT:
            _FAST_DXF_FILE_CACHE.pop(next(iter(_FAST_DXF_FILE_CACHE)))
        _FAST_DXF_FILE_CACHE[cache_key] = fast_doc
    return fast_doc


def _load_dxf_doc(dxf_path_or_doc: str | Path | ezdxf.document.Drawing) -> Any:
    if isinstance(dxf_path_or_doc, (str, Path)):
        if not _READONLY_PARSE_SCOPE.get():
            fast_doc = _try_fast_load_ascii_pid_dxf(dxf_path_or_doc)
            if fast_doc is not None:
                return fast_doc
        return ezdxf.readfile(Path(dxf_path_or_doc))
    if hasattr(dxf_path_or_doc, "modelspace") and hasattr(dxf_path_or_doc, "blocks"):
        return dxf_path_or_doc
    raise TypeError(f"Expected DXF path or ezdxf Drawing, got {type(dxf_path_or_doc)!r}")


_drawing_result = local()
_component_values = attrgetter(*_ComponentRec.__slots__)
_text_values = attrgetter(*_TextItem.__slots__)
_piece_values = attrgetter(*_RawCurvePiece.__slots__)
_arrow_values = attrgetter(*_FlowArrow.__slots__)


def _drawing_topology_input(
    snap_tol: float,
    components: list[_ComponentRec],
    texts: list[_TextItem],
    raw_pieces: list[_RawCurvePiece],
    flow_arrows: list[_FlowArrow],
    solder_dots: list[tuple[float, float, float, str]],
    open_v_poly_candidates: list[tuple[str, list[tuple[float, float]]]],
) -> bytes | None:
    """Freeze all normalized inputs consumed by the connectivity pass.

    Drawing entities, block contents, attributes and layers can change in
    place. Never use a drawing identity, entity count or handle as evidence
    of unchanged content. Arc metadata is not scalar, so defer those graphs.
    """
    if any(piece.arc_meta is not None for piece in raw_pieces):
        return None
    try:
        # Format 2 stores values without depending on Python object sharing.
        return marshal.dumps((
            snap_tol, list(map(_component_values, components)), list(map(_text_values, texts)),
            list(map(_piece_values, raw_pieces)), list(map(_arrow_values, flow_arrows)),
            solder_dots, open_v_poly_candidates,
        ), 2)
    except (TypeError, ValueError):
        return None


def extract_pid_netlist(
    dxf_path_or_doc: str | Path | ezdxf.document.Drawing,
    *,
    snap_tol_mm: float = 2.0,
) -> dict[str, Any]:
    """Extract a curve-native topological P&ID netlist (`cad-pid-netlist/v1`) from a DXF path or Drawing."""
    snap_tol = float(snap_tol_mm)
    if not isfinite(snap_tol) or snap_tol <= 0.0:
        raise ValueError(f"snap_tol_mm must be finite and > 0, got {snap_tol_mm!r}")
    gc_was_enabled = gc.isenabled()
    if gc_was_enabled:
        gc.disable()
    try:
        return _extract_pid_netlist_impl(dxf_path_or_doc, snap_tol)
    finally:
        if gc_was_enabled:
            gc.enable()


def _extract_pid_netlist_impl(
    dxf_path_or_doc: str | Path | ezdxf.document.Drawing,
    snap_tol: float,
) -> dict[str, Any]:
    doc = _load_dxf_doc(dxf_path_or_doc)
    file_input = isinstance(dxf_path_or_doc, (str, Path)) and isinstance(doc, _FastDxfDoc)
    if file_input:
        # The parsed file is bound to a digest of its current bytes. Only
        # restore process-local snapshots written by this function, never
        # DXF data or persisted bytes. Each caller gets fresh containers.
        cached = doc._netlist
        if cached is not None and cached[0] == snap_tol:
            return marshal.loads(cached[1])
    msp = list(doc.modelspace())
    grid_cell_size = max(4.0 * snap_tol, 10.0)
    sampled_cache: dict[str, list[tuple[list[tuple[float, float]], _ArcMeta | None]]] = {}

    def _sample_cached(ent: Any, eh_key: str) -> list[tuple[list[tuple[float, float]], _ArcMeta | None]]:
        cached = sampled_cache.get(eh_key)
        if cached is None:
            cached = _sample_entity_polylines(ent)
            sampled_cache[eh_key] = cached
        return cached

    # Bucket modelspace entities in a single pass to eliminate repeated full-modelspace scans
    msp_texts: list[Any] = []
    msp_inserts: list[Any] = []
    msp_circles: list[Any] = []
    msp_solids_leaders: list[Any] = []
    msp_closed_cands: list[Any] = []
    msp_lines: list[Any] = []
    msp_curves: list[Any] = []
    has_poly = False
    for ent in msp:
        dt = ent.dxftype()
        if dt == "LINE":
            msp_lines.append(ent)
            msp_curves.append(ent)
        elif dt == "INSERT":
            msp_inserts.append(ent)
        elif dt in {"LWPOLYLINE", "POLYLINE"}:
            has_poly = True
            msp_closed_cands.append(ent)
            msp_curves.append(ent)
        elif dt in {"TEXT", "MTEXT"}:
            msp_texts.append(ent)
        elif dt == "CIRCLE":
            msp_circles.append(ent)
        elif dt in {"ARC", "SPLINE"}:
            msp_curves.append(ent)
        elif dt == "ELLIPSE":
            msp_closed_cands.append(ent)
            msp_curves.append(ent)
        elif dt in {"SOLID", "LEADER"}:
            msp_solids_leaders.append(ent)

    # 1. Detect sheet borders so frames are never treated as process pipes or components
    frame_handles: set[str] = (
        _detect_sheet_frame_handles(msp, sample_cache=sampled_cache)[0]
        if has_poly
        else set()
    )

    # 2. Extract modelspace TEXT and MTEXT annotations
    texts: list[_TextItem] = []
    for ent in msp_texts:
        dt = ent.dxftype()
        layer = str(ent.dxf.get("layer", "0") or "0")
        if _is_text_ignore_layer(layer):
            continue
        eh = str(ent.dxf.handle).upper()
        if dt == "TEXT":
            raw_t = str(ent.dxf.get("text", "") or "")
            txt = _normalize_dxf_text(raw_t)
            if not txt:
                continue
            h = abs(float(ent.dxf.get("height", 2.5) or 2.5))
            rot = float(ent.dxf.get("rotation", 0.0) or 0.0) % 360.0
            try:
                _, p1, p2 = ent.get_placement()
                anchor = p1 if p1 is not None else ent.dxf.insert
                if p1 is not None and p2 is not None and int(ent.dxf.get("halign", 0)) in (3, 5):
                    ax = 0.5 * (float(p1.x) + float(p2.x))
                    ay = 0.5 * (float(p1.y) + float(p2.y))
                else:
                    ax, ay = float(anchor.x), float(anchor.y)
            except Exception:
                ins = ent.dxf.insert
                ax, ay = float(ins.x), float(ins.y)
            est_w = max(h, 0.65 * h * len(txt))
            halign = int(ent.dxf.get("halign", 0))
            if halign in (1, 4):
                cx = ax
            elif halign == 2:
                cx = ax - 0.5 * est_w * cos(radians(rot))
            else:
                cx = ax + 0.5 * est_w * cos(radians(rot))
            cy = ay + 0.35 * h
            half_w, half_h = 0.5 * est_w, 0.5 * h
            texts.append(
                _TextItem(
                    handle=eh,
                    layer=layer,
                    text=txt,
                    cx=cx,
                    cy=cy,
                    height=h,
                    rotation_deg=rot,
                    aabb=(cx - half_w, cy - half_h, cx + half_w, cy + half_h),
                )
            )
        else:
            raw_m = str(ent.text if hasattr(ent, "text") else ent.dxf.get("text", "") or "")
            txt = _normalize_dxf_text(raw_m)
            if not txt:
                continue
            h = abs(float(ent.dxf.get("char_height", 2.5) or 2.5))
            ins = ent.dxf.get("insert", (0.0, 0.0, 0.0))
            cx, cy = float(ins.x), float(ins.y)
            try:
                rot = float(ent.get_rotation()) % 360.0
            except Exception:
                rot = float(ent.dxf.get("rotation", 0.0) or 0.0) % 360.0
            est_w = max(h, 0.65 * h * len(txt))
            texts.append(
                _TextItem(
                    handle=eh,
                    layer=layer,
                    text=txt,
                    cx=cx,
                    cy=cy,
                    height=h,
                    rotation_deg=rot,
                    aabb=(cx - 0.5 * est_w, cy - 0.5 * h, cx + 0.5 * est_w, cy + 0.5 * h),
                )
            )

    # Pre-index candidate component-tag texts so component tag searches skip stream/note labels
    comp_tag_texts: list[tuple[_TextItem, str, str | None]] = []
    stream_text_candidates: list[_TextItem] = []
    for ti in texts:
        tk, ts = _classify_tag_or_name(ti.text)
        if tk is not None:
            comp_tag_texts.append((ti, tk, ts))
        elif len(ti.text.strip()) >= 2:
            stream_text_candidates.append(ti)
    comp_tag_grid: UniformSpatialGrid2D | None = None
    if len(comp_tag_texts) > 16:
        comp_tag_grid = UniformSpatialGrid2D(max(32.0, grid_cell_size))
        for idx_ct, (ti_ct, _tk_ct, _ts_ct) in enumerate(comp_tag_texts):
            comp_tag_grid.insert_aabb(idx_ct, ti_ct.cx, ti_ct.cy, ti_ct.cx, ti_ct.cy)

    # Block local geometry cache: `(polylines, circles, explicit_ports, internal_texts, is_cv, cv_uv, has_bowtie)`
    block_geom_cache: dict[
        str,
        tuple[
            list[list[tuple[float, float]]],
            list[tuple[float, float, float]],
            list[tuple[float, float]],
            list[str],
            bool,
            tuple[float, float] | None,
            bool,
        ]
        | None,
    ] = {}
    scaled_variant_cache: dict[tuple[str, float, float, float], _ScaledBlockVariant] = {}
    block_only_kind_cache: dict[str, tuple[str | None, str | None]] = {}
    is_fast_doc = isinstance(doc, _FastDxfDoc)

    def _get_block_template(
        b_name: str,
    ) -> tuple[
        list[list[tuple[float, float]]],
        list[tuple[float, float, float]],
        list[tuple[float, float]],
        list[str],
        bool,
        tuple[float, float] | None,
        bool,
    ] | None:
        b_key = b_name.upper()
        if b_key in block_geom_cache:
            return block_geom_cache[b_key]
        blk_ents: Sequence[Any] | None = None
        if is_fast_doc:
            blk_ents = doc.blocks.get(b_key)
        else:
            try:
                if b_name in doc.blocks:
                    blk_rec = doc.blocks.get(b_name)
                    bp = getattr(blk_rec, "base_point", None)
                    if bp is not None and (abs(float(bp.x)) > 1e-6 or abs(float(bp.y)) > 1e-6):
                        block_geom_cache[b_key] = None
                        return None
                    blk_ents = list(blk_rec)
            except Exception:
                blk_ents = None
        if blk_ents is None:
            block_geom_cache[b_key] = None
            return None

        t_polys: list[list[tuple[float, float]]] = []
        t_circs: list[tuple[float, float, float]] = []
        t_ports: list[tuple[float, float]] = []
        t_texts: list[str] = []
        for be in blk_ents:
            bdt = be.dxftype()
            if bdt in {"INSERT", "SOLID", "MTEXT", "POLYLINE", "ELLIPSE"}:
                block_geom_cache[b_key] = None
                return None
            if float(be.dxf.get("extrusion", _DEFAULT_EXTRUSION)[2]) < 0.999:
                block_geom_cache[b_key] = None
                return None
            blyr = str(be.dxf.get("layer", "0") or "0").upper()
            is_pm = any(blyr.startswith(p) or p in blyr for p in ("PORT", "NOZZLE", "CONN", "PIN"))
            if bdt == "POINT":
                if is_pm:
                    loc = be.dxf.location
                    t_ports.append((float(loc.x), float(loc.y)))
            elif bdt == "CIRCLE":
                cc = be.dxf.center
                cr = float(be.dxf.get("radius", 0.0) or 0.0)
                if is_pm and cr <= 3.0:
                    t_ports.append((float(cc.x), float(cc.y)))
                elif cr > 1e-5:
                    t_circs.append((float(cc.x), float(cc.y), cr))
            elif bdt in {"LINE", "ARC", "LWPOLYLINE", "SPLINE"}:
                for pts_p, _ in _sample_entity_polylines(be):
                    t_polys.append(pts_p)
            elif bdt == "TEXT":
                vt = _normalize_dxf_text(str(be.dxf.get("text", "") or ""))
                if vt:
                    if any(vt.upper().startswith(p) for p in ("PORT", "NOZZLE")):
                        try:
                            vp = be.dxf.insert
                            t_ports.append((float(vp.x), float(vp.y)))
                        except Exception:
                            pass
                    else:
                        t_texts.append(vt)

        loc_is_cv, loc_cv_uv = _detect_check_valve_geometry_and_dir(t_polys, t_circs)
        loc_bowtie = any(_is_bowtie_valve_polygon(pl) for pl in t_polys)
        tmpl = (t_polys, t_circs, t_ports, t_texts, loc_is_cv, loc_cv_uv, loc_bowtie)
        block_geom_cache[b_key] = tmpl
        return tmpl

    def _get_scaled_variant(
        b_key: str,
        tmpl_b: tuple[
            list[list[tuple[float, float]]],
            list[tuple[float, float, float]],
            list[tuple[float, float]],
            list[str],
            bool,
            tuple[float, float] | None,
            bool,
        ],
        xscale: float,
        yscale: float,
        rot_deg: float,
    ) -> _ScaledBlockVariant:
        raw_v_key = (b_key, xscale, yscale, rot_deg)
        t_polys, t_circs, t_ports, t_texts, loc_is_cv, loc_cv_uv, loc_bowtie = tmpl_b
        r_rad_i = radians(rot_deg)
        ca_i, sa_i = cos(r_rad_i), sin(r_rad_i)
        m00, m01 = xscale * ca_i, -yscale * sa_i
        m10, m11 = xscale * sa_i, yscale * ca_i
        rel_polys: list[list[tuple[float, float]]] = [
            [(lx * m00 + ly * m01, lx * m10 + ly * m11) for lx, ly in pl]
            for pl in t_polys
        ]
        # A small difference in INSERT scales can be large in world units.
        is_uniform_xy = abs(xscale) == abs(yscale)
        rel_circs: list[tuple[float, float, float]] = []
        if is_uniform_xy:
            s_abs = abs(xscale)
            rel_circs = [
                (cx_l * m00 + cy_l * m01, cx_l * m10 + cy_l * m11, cr_l * s_abs)
                for cx_l, cy_l, cr_l in t_circs
            ]
        else:
            for cx_l, cy_l, cr_l in t_circs:
                ox_c = cx_l * m00 + cy_l * m01
                oy_c = cx_l * m10 + cy_l * m11
                rx0, ry0 = cr_l * m00, cr_l * m01
                rx1, ry1 = cr_l * m10, cr_l * m11
                rel_polys.append(
                    [(ox_c + uc * rx0 + vc * ry0, oy_c + uc * rx1 + vc * ry1) for uc, vc in _UNIT_CIRCLE_64]
                )
        rel_ports = tuple((px_l * m00 + py_l * m01, px_l * m10 + py_l * m11) for px_l, py_l in t_ports)

        if is_uniform_xy:
            sv_is_cv = loc_is_cv
            sv_bowtie = loc_bowtie
            sv_cv_uv = (
                _normalize_uv(loc_cv_uv[0] * m00 + loc_cv_uv[1] * m01, loc_cv_uv[0] * m10 + loc_cv_uv[1] * m11)
                if loc_cv_uv is not None
                else None
            )
        else:
            sv_is_cv, sv_cv_uv = _detect_check_valve_geometry_and_dir(rel_polys, rel_circs)
            sv_bowtie = any(_is_bowtie_valve_polygon(pl) for pl in rel_polys)

        all_rx: list[float] = []
        all_ry: list[float] = []
        for pl in rel_polys:
            for px_r, py_r in pl:
                all_rx.append(px_r)
                all_ry.append(py_r)
        for ccx, ccy, cr in rel_circs:
            all_rx.extend((ccx - cr, ccx + cr))
            all_ry.extend((ccy - cr, ccy + cr))
        for ppx, ppy in rel_ports:
            all_rx.append(ppx)
            all_ry.append(ppy)
        if all_rx and all_ry:
            rxmin, rymin, rxmax, rymax = min(all_rx), min(all_ry), max(all_rx), max(all_ry)
        else:
            rxmin, rymin, rxmax, rymax = -3.0, -3.0, 3.0, 3.0

        rxmid, rymid = 0.5 * (rxmin + rxmax), 0.5 * (rymin + rymax)
        rcand_list: list[tuple[float, float]] = [
            (rxmin, rymid),
            (rxmax, rymid),
            (rxmid, rymin),
            (rxmid, rymax),
        ]
        if rxmin <= 0.0 <= rxmax and rymin <= 0.0 <= rymax:
            for p_ins_rel in ((rxmin, 0.0), (rxmax, 0.0), (0.0, rymin), (0.0, rymax)):
                if not any(hypot(p_ins_rel[0] - q[0], p_ins_rel[1] - q[1]) <= 0.1 for q in rcand_list):
                    rcand_list.append(p_ins_rel)

        int_tag = ""
        for vt in t_texts:
            if _is_component_tag_text(vt):
                int_tag = vt
                break

        tri_rel: tuple[tuple[float, float], ...] | None = None
        if len(rel_polys) == 1 and len(rel_polys[0]) >= 4:
            pl0_r = rel_polys[0]
            if hypot(pl0_r[-1][0] - pl0_r[0][0], pl0_r[-1][1] - pl0_r[0][1]) <= 1e-3:
                tri_rel = tuple(pl0_r)

        sv = _ScaledBlockVariant(
            rxmin=rxmin,
            rymin=rymin,
            rxmax=rxmax,
            rymax=rymax,
            rel_ports=rel_ports,
            rel_cand_ports=tuple(rcand_list),
            internal_texts=tuple(t_texts),
            internal_tag=int_tag,
            is_geom_cv=sv_is_cv,
            geom_cv_uv=sv_cv_uv,
            has_bowtie=sv_bowtie,
            single_tri_rel_verts=tri_rel,
        )
        # Rounding scales here can alias distinct shapes on large blocks.
        scaled_variant_cache[raw_v_key] = sv
        return sv

    # 3. Extract INSERT blocks (components vs flow arrows)
    components: list[_ComponentRec] = []
    flow_arrows: list[_FlowArrow] = []
    consumed_handles: set[str] = set(frame_handles)
    block_flags_cache: dict[str, tuple[bool, bool]] = {}
    search_margin = max(14.0, 3.5 * snap_tol)

    for ent in msp_inserts:
        dxf_ins = ent.dxf
        eh = ent.handle if is_fast_doc else str(dxf_ins.handle).upper()
        layer = ent._layer if is_fast_doc else str(getattr(dxf_ins, "layer", "0") or "0")
        if _is_sheet_ignore_layer(layer):
            consumed_handles.add(eh)
            continue
        if is_fast_doc:
            bname = ent._name
        else:
            bname = str(getattr(dxf_ins, "name", "") or "")
        b_up = bname.upper()
        b_flags = block_flags_cache.get(b_up)
        if b_flags is None:
            ig_b = any(k in b_up for k in ("TITLE", "BORDER", "FRAME", "LEGEND", "TABLE", "标题栏", "图框")) or b_up.startswith(
                ("*D", "*X")
            )
            ar_b = (not ig_b) and any(k in b_up for k in ("ARROW", "箭头", "流向")) and not any(
                k in b_up for k in ("VALVE", "CHECK", "NRV", "CV", "OPC", "PUMP", "EQUIP")
            )
            b_flags = (ig_b, ar_b)
            block_flags_cache[b_up] = b_flags
        if b_flags[0]:
            consumed_handles.add(eh)
            continue

        if is_fast_doc:
            ins_pt = ent.insert
            ext_z_ins = 1.0
            ix, iy = ins_pt.x, ins_pt.y
            rot_deg = ent._rotation
            xscale = ent._xscale
            yscale = ent._yscale
        else:
            ins_pt = dxf_ins.insert
            ext_z_ins = float(dxf_ins.extrusion[2]) if dxf_ins.hasattr("extrusion") else 1.0
            if ext_z_ins > 0.999:
                ix, iy = float(ins_pt.x), float(ins_pt.y)
            else:
                try:
                    ins_wcs = ent.ocs().to_wcs((float(ins_pt.x), float(ins_pt.y), float(ins_pt.z)))
                    ix, iy = float(ins_wcs.x), float(ins_wcs.y)
                except Exception:
                    ix, iy = float(ins_pt.x), float(ins_pt.y)
            rot_deg = float(dxf_ins.rotation) if dxf_ins.hasattr("rotation") else 0.0
            xscale = float(dxf_ins.xscale) if dxf_ins.hasattr("xscale") else 1.0
            yscale = float(dxf_ins.yscale) if dxf_ins.hasattr("yscale") else 1.0
            if xscale == 0.0:
                xscale = 1.0
            if yscale == 0.0:
                yscale = 1.0
        sign_x = (-1.0 if xscale < 0.0 else 1.0) * (-1.0 if ext_z_ins < -0.5 else 1.0)

        attribs: dict[str, str] = {}
        if is_fast_doc:
            for att in ent.attribs:
                atag = att._tag.strip().upper()
                aval = _normalize_dxf_text(att._text)
                if atag and aval:
                    attribs[atag] = aval
        else:
            for att in getattr(ent, "attribs", ()):
                adxf = att.dxf
                atag = str(getattr(adxf, "tag", "") or "").strip().upper()
                aval = _normalize_dxf_text(str(getattr(adxf, "text", "") or ""))
                if atag and aval:
                    attribs[atag] = aval

        polylines_b: list[list[tuple[float, float]]] = []
        circles_b: list[tuple[float, float, float]] = []
        explicit_ports_b: list[tuple[float, float]] = []
        internal_texts: list[str] = []
        solid_arrows_b: list[tuple[tuple[float, float], tuple[float, float]]] = []
        sv_b: _ScaledBlockVariant | None = None
        used_tmpl = False
        is_geom_cv = False
        geom_cv_uv: tuple[float, float] | None = None
        has_bowtie_b = False

        if ext_z_ins > 0.999 and abs(xscale) > 1e-6 and abs(yscale) > 1e-6:
            sv_b = scaled_variant_cache.get((b_up, xscale, yscale, rot_deg))
            if sv_b is None:
                tmpl_b = _get_block_template(bname)
                if tmpl_b is not None:
                    sv_b = _get_scaled_variant(b_up, tmpl_b, xscale, yscale, rot_deg)
        if sv_b is not None:
            used_tmpl = True
            is_geom_cv = sv_b.is_geom_cv
            geom_cv_uv = sv_b.geom_cv_uv
            has_bowtie_b = sv_b.has_bowtie
            if sv_b.rel_ports:
                explicit_ports_b = [(ix + rx, iy + ry) for rx, ry in sv_b.rel_ports]
        else:
            try:
                virt_ents = list(ent.virtual_entities())
            except (ezdxf.DXFError, ValueError, ZeroDivisionError):
                virt_ents = []

            for ve in virt_ents:
                vdt = ve.dxftype()
                vlyr = str(ve.dxf.get("layer", "0") or "0").upper()
                is_port_marker = any(vlyr.startswith(p) or p in vlyr for p in ("PORT", "NOZZLE", "CONN", "PIN"))
                if vdt == "POINT":
                    loc = ve.dxf.location
                    if is_port_marker:
                        explicit_ports_b.append((float(loc.x), float(loc.y)))
                elif vdt == "CIRCLE":
                    cc = ve.dxf.center
                    cr = float(ve.dxf.get("radius", 0.0) or 0.0)
                    if is_port_marker and cr <= 3.0:
                        explicit_ports_b.append((float(cc.x), float(cc.y)))
                    elif cr > 1e-5:
                        circles_b.append((float(cc.x), float(cc.y), cr))
                elif vdt == "SOLID":
                    sa = _extract_solid_triangle_arrow(ve)
                    if sa is not None:
                        solid_arrows_b.append(sa)
                    pts_s = []
                    for attr in ("vtx0", "vtx1", "vtx2", "vtx3"):
                        if ve.dxf.hasattr(attr):
                            vv = getattr(ve.dxf, attr)
                            pts_s.append((float(vv.x), float(vv.y)))
                    if len(pts_s) >= 3:
                        pts_s.append(pts_s[0])
                        polylines_b.append(pts_s)
                elif vdt in {"LINE", "ARC", "LWPOLYLINE", "POLYLINE", "SPLINE", "ELLIPSE"}:
                    for pts_p, _ in _sample_entity_polylines(ve):
                        polylines_b.append(pts_p)
                elif vdt in {"TEXT", "MTEXT"}:
                    vt = _normalize_dxf_text(
                        str(ve.text if vdt == "MTEXT" and hasattr(ve, "text") else ve.dxf.get("text", "") or "")
                    )
                    if vt:
                        if any(vt.upper().startswith(p) for p in ("PORT", "NOZZLE")):
                            try:
                                vp = ve.dxf.insert
                                explicit_ports_b.append((float(vp.x), float(vp.y)))
                            except Exception:
                                pass
                        else:
                            internal_texts.append(vt)

        # Inline flow arrow block check
        is_arrow_block = b_flags[1]
        if is_arrow_block and not attribs:
            if solid_arrows_b:
                arr_uv = solid_arrows_b[0][1]
            else:
                arr_geom_uv = geom_cv_uv if used_tmpl else _detect_check_valve_geometry_and_dir(polylines_b, circles_b)[1]
                arr_uv = arr_geom_uv or (cos(radians(rot_deg)) * sign_x, sin(radians(rot_deg)) * sign_x)
            flow_arrows.append(_FlowArrow(handle=eh, xy=(ix, iy), dir_uv=arr_uv))
            consumed_handles.add(eh)
            continue

        # Compute WCS physical contour bbox (excluding text floaters)
        if sv_b is not None:
            bbox = (ix + sv_b.rxmin, iy + sv_b.rymin, ix + sv_b.rxmax, iy + sv_b.rymax)
        else:
            all_xs: list[float] = []
            all_ys: list[float] = []
            for pl in polylines_b:
                for px, py in pl:
                    all_xs.append(px)
                    all_ys.append(py)
            for ccx, ccy, cr in circles_b:
                all_xs.extend((ccx - cr, ccx + cr))
                all_ys.extend((ccy - cr, ccy + cr))
            for ppx, ppy in explicit_ports_b:
                all_xs.append(ppx)
                all_ys.append(ppy)
            if all_xs and all_ys:
                bbox = (min(all_xs), min(all_ys), max(all_xs), max(all_ys))
            else:
                bbox = (ix - 3.0, iy - 3.0, ix + 3.0, iy + 3.0)

        # Determine tag from ATTRIBs or internal texts
        tag_val = ""
        if attribs:
            for k_try in ("TAG", "ID", "EQUIP_ID", "VALVE_ID", "INST_ID", "NAME", "CODE", "LABEL", "NO"):
                if k_try in attribs and attribs[k_try]:
                    tag_val = attribs[k_try]
                    break
            if not tag_val:
                for v in attribs.values():
                    if _is_component_tag_text(v):
                        tag_val = v
                        break
        if not tag_val:
            if sv_b is not None:
                tag_val = sv_b.internal_tag
            else:
                for vt in internal_texts:
                    if _is_component_tag_text(vt):
                        tag_val = vt
                        break

        if not used_tmpl:
            is_geom_cv, geom_cv_uv = _detect_check_valve_geometry_and_dir(polylines_b, circles_b)
            has_bowtie_b = any(_is_bowtie_valve_polygon(pl) for pl in polylines_b)
        if not tag_val and not attribs:
            cached_bk = block_only_kind_cache.get(b_up)
            if cached_bk is None:
                cached_bk = _classify_tag_or_name("", bname, None)
                block_only_kind_cache[b_up] = cached_bk
            kind, subkind = cached_bk
        else:
            kind, subkind = _classify_tag_or_name(tag_val, bname, attribs)

        # Bind nearby modelspace component tag if still untagged (or refine generic block classification)
        best_ti: _TextItem | None = None
        best_td = float("inf")
        if comp_tag_texts and (not tag_val or kind is None):
            if comp_tag_grid is not None:
                cand_ct_idxs = comp_tag_grid.query_aabb(
                    bbox[0] - search_margin,
                    bbox[1] - search_margin,
                    bbox[2] + search_margin,
                    bbox[3] + search_margin,
                )
                for idx_ct_hit in sorted(cand_ct_idxs):
                    ti = comp_tag_texts[idx_ct_hit][0]
                    if ti.bound_to_component:
                        continue
                    dx_t = max(bbox[0] - ti.cx, 0.0, ti.cx - bbox[2])
                    dy_t = max(bbox[1] - ti.cy, 0.0, ti.cy - bbox[3])
                    d_t = hypot(dx_t, dy_t)
                    if d_t <= search_margin and d_t < best_td:
                        best_td = d_t
                        best_ti = ti
            else:
                for ti, _tk, _ts in comp_tag_texts:
                    if ti.bound_to_component:
                        continue
                    dx_t = max(bbox[0] - ti.cx, 0.0, ti.cx - bbox[2])
                    dy_t = max(bbox[1] - ti.cy, 0.0, ti.cy - bbox[3])
                    d_t = hypot(dx_t, dy_t)
                    if d_t <= search_margin and d_t < best_td:
                        best_td = d_t
                        best_ti = ti
        if best_ti is not None:
            best_ti.bound_to_component = True
            if not tag_val:
                tag_val = best_ti.text
            t_kind, t_sub = _classify_tag_or_name(best_ti.text, bname, attribs)
            if t_kind is not None:
                # Preserve explicit CONTROL_VALVE block override if any, else adopt tag kind
                if kind == "valve" and t_kind == "check_valve" and "CONTROL_VALVE" in b_up:
                    pass
                else:
                    kind = t_kind
                    subkind = t_sub or subkind

        if kind is None:
            if is_geom_cv:
                kind, subkind = ("check_valve", "check_valve")
            elif has_bowtie_b:
                kind, subkind = ("valve", None)
            else:
                kind, subkind = ("equipment", None)

        flow_uv: tuple[float, float] | None = None
        if kind == "check_valve":
            for fk in ("FLOW_DIR", "FLOW_DIRECTION", "DIR", "DIRECTION"):
                if fk in attribs:
                    flow_uv = _parse_flow_dir_attrib(attribs[fk])
                    if flow_uv is not None:
                        break
            if flow_uv is None and geom_cv_uv is not None:
                flow_uv = geom_cv_uv
            if flow_uv is None and solid_arrows_b:
                flow_uv = solid_arrows_b[0][1]
            if flow_uv is None:
                try:
                    m44_ins = ent.matrix44()
                    p0_w = m44_ins.transform((0.0, 0.0, 0.0))
                    p1_w = m44_ins.transform((1.0, 0.0, 0.0))
                    flow_uv = _normalize_uv(float(p1_w.x) - float(p0_w.x), float(p1_w.y) - float(p0_w.y))
                except Exception:
                    flow_uv = None
                if flow_uv is None:
                    r_rad = radians(rot_deg)
                    flow_uv = (cos(r_rad) * sign_x, sin(r_rad) * sign_x)
            if sv_b is not None and sv_b.single_tri_rel_verts is not None:
                polylines_b = [[(ix + vx, iy + vy) for vx, vy in sv_b.single_tri_rel_verts]]

        xmin, ymin, xmax, ymax = bbox
        xmid, ymid = 0.5 * (xmin + xmax), 0.5 * (ymin + ymax)
        if sv_b is not None:
            # Candidate ports are used only when no real connection or
            # explicit port can be resolved. Keep the immutable offsets
            # until then, preserving the original translate-after-scale order.
            cand_ports: Sequence[tuple[float, float]] = sv_b.rel_cand_ports
        else:
            abs_candidates = [
                (xmin, ymid),
                (xmax, ymid),
                (xmid, ymin),
                (xmid, ymax),
            ]
            # Include insertion-line projections onto bbox faces (critical for valves with asymmetric stems/handwheels!)
            if xmin <= ix <= xmax and ymin <= iy <= ymax:
                for p_ins_edge in ((xmin, iy), (xmax, iy), (ix, ymin), (ix, ymax)):
                    if not any(hypot(p_ins_edge[0] - q[0], p_ins_edge[1] - q[1]) <= 0.1 for q in abs_candidates):
                        abs_candidates.append(p_ins_edge)
            cand_ports = abs_candidates

        center_xy = (
            (ix, iy)
            if (kind in {"valve", "check_valve"} and xmin - 1.0 <= ix <= xmax + 1.0 and ymin - 1.0 <= iy <= ymax + 1.0)
            else (xmid, ymid)
        )

        components.append(
            _ComponentRec(
                comp_id=f"comp_{len(components) + 1}",
                handle=eh,
                handles=[eh],
                tag=tag_val or bname or eh,
                kind=kind,
                subkind=subkind,
                block_name=bname or None,
                layer=layer,
                center_xy=center_xy,
                bbox=bbox,
                rotation_deg=rot_deg,
                flow_dir_uv=flow_uv,
                attribs=attribs,
                explicit_ports=explicit_ports_b,
                candidate_ports=cand_ports,
                candidate_origin=(ix, iy) if sv_b is not None else None,
                contour_polylines=polylines_b,
                contour_circles=circles_b,
            )
        )
        consumed_handles.add(eh)

    # 4. Detect solder/junction dots (small CIRCLEs / 2-arc DONUTs) vs standalone CIRCLE components
    solder_dots: list[tuple[float, float, float, str]] = []  # (cx, cy, radius, handle)
    circle_ents: list[tuple[str, str, float, float, float]] = []
    for ent in msp_circles:
        eh = str(ent.dxf.handle).upper()
        if eh in consumed_handles:
            continue
        layer = str(ent.dxf.get("layer", "0") or "0")
        if _is_sheet_ignore_layer(layer):
            consumed_handles.add(eh)
            continue
        cc = ent.dxf.center
        cx, cy = float(cc.x), float(cc.y)
        r = float(ent.dxf.get("radius", 0.0) or 0.0)
        if r <= 1e-5:
            consumed_handles.add(eh)
            continue
        circle_ents.append((eh, layer, cx, cy, r))

    # Check each modelspace CIRCLE for component tags (including 2-line ISA bubbles like "FT" + "101")
    for eh, layer, cx, cy, r in circle_ents:
        consumed_handles.add(eh)
        inside_texts = [
            ti
            for ti in texts
            if not ti.bound_to_component and hypot(ti.cx - cx, ti.cy - cy) <= r + max(2.0, 0.5 * snap_tol)
        ]
        nearby_tag: _TextItem | None = None
        combined_tag = ""
        kind_c: str | None = None
        sub_c: str | None = None

        for ti in inside_texts:
            kc, sc = _classify_tag_or_name(ti.text)
            if kc is not None:
                nearby_tag = ti
                combined_tag = ti.text
                kind_c, sub_c = kc, sc
                break

        # Two-line ISA instrument bubble (e.g. "FT" over "101")
        if kind_c is None and len(inside_texts) >= 2 and r <= 20.0:
            sorted_in = sorted(inside_texts, key=lambda t: -t.cy)
            cand_join = f"{sorted_in[0].text.strip()}-{sorted_in[1].text.strip()}"
            if _RE_INSTRUMENT_PREFIX_ONLY.match(sorted_in[0].text.strip()) and sorted_in[1].text.strip().isdigit():
                kind_c, sub_c = ("instrument", None)
                combined_tag = cand_join
                for ti in sorted_in[:2]:
                    ti.bound_to_component = True

        # Check nearby external component tag if r >= 2.5 mm
        if kind_c is None and r >= 2.5:
            best_d = float("inf")
            for ti in texts:
                if ti.bound_to_component:
                    continue
                kc, sc = _classify_tag_or_name(ti.text)
                if kc is None:
                    continue
                d_edge = abs(hypot(ti.cx - cx, ti.cy - cy) - r)
                if (hypot(ti.cx - cx, ti.cy - cy) <= r + max(12.0, 3.0 * snap_tol)) and d_edge < best_d:
                    best_d = d_edge
                    nearby_tag = ti
                    combined_tag = ti.text
                    kind_c, sub_c = kc, sc

        if kind_c is not None:
            if nearby_tag is not None:
                nearby_tag.bound_to_component = True
            bbox_c = (cx - r, cy - r, cx + r, cy + r)
            components.append(
                _ComponentRec(
                    comp_id=f"comp_{len(components) + 1}",
                    handle=eh,
                    handles=[eh],
                    tag=combined_tag or eh,
                    kind=kind_c,
                    subkind=sub_c,
                    block_name=None,
                    layer=layer,
                    center_xy=(cx, cy),
                    bbox=bbox_c,
                    candidate_ports=[(cx - r, cy), (cx + r, cy), (cx, cy - r), (cx, cy + r)],
                    contour_circles=[(cx, cy, r)],
                )
            )
        elif r <= 4.0 * snap_tol:
            solder_dots.append((cx, cy, r, eh))
        elif _is_component_layer(layer) or r >= 4.5:
            sub_guess = "pump" if "PUMP" in layer.upper() else ("instrument" if "INST" in layer.upper() else None)
            kind_guess = "instrument" if sub_guess == "instrument" else "equipment"
            bbox_c = (cx - r, cy - r, cx + r, cy + r)
            components.append(
                _ComponentRec(
                    comp_id=f"comp_{len(components) + 1}",
                    handle=eh,
                    handles=[eh],
                    tag=eh,
                    kind=kind_guess,
                    subkind=sub_guess,
                    block_name=None,
                    layer=layer,
                    center_xy=(cx, cy),
                    bbox=bbox_c,
                    candidate_ports=[(cx - r, cy), (cx + r, cy), (cx, cy - r), (cx, cy + r)],
                    contour_circles=[(cx, cy, r)],
                )
            )

    # 5. Extract standalone SOLID / LEADER flow arrows and standalone closed component contours
    for ent in msp_solids_leaders:
        dt = ent.dxftype()
        eh = str(ent.dxf.handle).upper()
        if eh in consumed_handles:
            continue
        layer = str(ent.dxf.get("layer", "0") or "0")
        if _is_sheet_ignore_layer(layer):
            consumed_handles.add(eh)
            continue
        if dt == "SOLID":
            sa = _extract_solid_triangle_arrow(ent)
            if sa is not None:
                flow_arrows.append(_FlowArrow(handle=eh, xy=sa[0], dir_uv=sa[1]))
                consumed_handles.add(eh)
        elif dt == "LEADER":
            try:
                lverts = [(float(v[0]), float(v[1])) for v in ent.vertices]
                if len(lverts) >= 2:
                    uv_l = _normalize_uv(lverts[0][0] - lverts[1][0], lverts[0][1] - lverts[1][1])
                    if uv_l is not None:
                        flow_arrows.append(_FlowArrow(handle=eh, xy=lverts[0], dir_uv=uv_l))
                        consumed_handles.add(eh)
            except Exception:
                pass

    # Check closed LWPOLYLINE / POLYLINE / ELLIPSE / SPLINE for DONUT solder dots, small arrow triangles, or standalone components
    standalone_line_pool: list[tuple[str, str, float, float, float, float]] = []
    if msp_closed_cands:
        for ent in msp_lines:
            eh = str(ent.dxf.handle).upper()
            if eh not in consumed_handles and not _is_conductor_ignore_layer(str(ent.dxf.get("layer", "0") or "0")):
                s, e = ent.dxf.start, ent.dxf.end
                standalone_line_pool.append(
                    (eh, str(ent.dxf.get("layer", "0") or "0"), float(s.x), float(s.y), float(e.x), float(e.y))
                )

    for ent in msp_closed_cands:
        dt = ent.dxftype()
        eh = str(ent.dxf.handle).upper()
        if eh in consumed_handles:
            continue
        layer = str(ent.dxf.get("layer", "0") or "0")
        if _is_sheet_ignore_layer(layer):
            consumed_handles.add(eh)
            continue
        pieces = _sample_cached(ent, eh)
        if not pieces:
            continue
        pts_flat: list[tuple[float, float]] = []
        for p_pts, _ in pieces:
            for pt in p_pts:
                if not pts_flat or hypot(pt[0] - pts_flat[-1][0], pt[1] - pts_flat[-1][1]) > 1e-6:
                    pts_flat.append(pt)
        if len(pts_flat) < 3:
            continue
        is_closed = hypot(pts_flat[-1][0] - pts_flat[0][0], pts_flat[-1][1] - pts_flat[0][1]) <= 1e-2
        if not is_closed:
            continue

        xmin, ymin, xmax, ymax = _polyline_aabb(pts_flat)
        w, h = xmax - xmin, ymax - ymin
        cx, cy = 0.5 * (xmin + xmax), 0.5 * (ymin + ymax)

        # Check 2-arc DONUT solder dot (`radius <= 4.0 * snap_tol`)
        if (
            len(pieces) == 2
            and pieces[0][1] is not None
            and pieces[1][1] is not None
            and max(w, h) <= 8.0 * snap_tol
            and abs(w - h) <= 0.5
        ):
            r_donut = 0.25 * (w + h)
            if r_donut <= 4.0 * snap_tol:
                solder_dots.append((cx, cy, r_donut, eh))
                consumed_handles.add(eh)
                continue

        # Check nearby/interior component tag
        best_ti = None
        best_d = float("inf")
        for ti in texts:
            if ti.bound_to_component:
                continue
            kc, _ = _classify_tag_or_name(ti.text)
            if kc is None:
                continue
            dx_t = max(xmin - ti.cx, 0.0, ti.cx - xmax)
            dy_t = max(ymin - ti.cy, 0.0, ti.cy - ymax)
            d_t = hypot(dx_t, dy_t)
            if d_t <= max(12.0, 3.0 * snap_tol) and d_t < best_d:
                best_d = d_t
                best_ti = ti

        # Check standalone triangle + adjacent stop-bar LINE check valve
        extra_polys: list[list[tuple[float, float]]] = [pts_flat]
        extra_handles: list[str] = [eh]
        if dt in {"LWPOLYLINE", "POLYLINE"} and len(pieces) == 3 and max(w, h) <= 35.0:
            for l_eh, _l_lyr, lx1, ly1, lx2, ly2 in standalone_line_pool:
                if l_eh in consumed_handles:
                    continue
                llen = hypot(lx2 - lx1, ly2 - ly1)
                if 0.3 * min(w, h) <= llen <= 1.8 * max(w, h):
                    dx_l = max(xmin - max(lx1, lx2), 0.0, min(lx1, lx2) - xmax)
                    dy_l = max(ymin - max(ly1, ly2), 0.0, min(ly1, ly2) - ymax)
                    if hypot(dx_l, dy_l) <= max(1.0, 0.5 * snap_tol):
                        cand_polys = [pts_flat, [(lx1, ly1), (lx2, ly2)]]
                        is_cv_s, cv_uv_s = _detect_check_valve_geometry_and_dir(cand_polys, [])
                        if is_cv_s and cv_uv_s is not None:
                            extra_polys = cand_polys
                            extra_handles.append(l_eh)
                            break

        is_cv_geom, cv_geom_uv = _detect_check_valve_geometry_and_dir(extra_polys, [])
        is_bowtie = _is_bowtie_valve_polygon(pts_flat)

        if best_ti is not None or is_cv_geom or is_bowtie or _is_component_layer(layer):
            tag_s = ""
            kind_s: str | None = None
            sub_s: str | None = None
            if best_ti is not None:
                best_ti.bound_to_component = True
                tag_s = best_ti.text
                kind_s, sub_s = _classify_tag_or_name(tag_s)
            if kind_s is None:
                if is_cv_geom:
                    kind_s, sub_s = ("check_valve", "check_valve")
                elif is_bowtie:
                    kind_s, sub_s = ("valve", None)
                elif "INST" in layer.upper():
                    kind_s, sub_s = ("instrument", None)
                elif "VALVE" in layer.upper():
                    kind_s, sub_s = ("valve", None)
                elif "OPC" in layer.upper():
                    kind_s, sub_s = ("off_page_connector", None)
                else:
                    kind_s, sub_s = ("equipment", None)

            all_c_pts = [pt for pl in extra_polys for pt in pl]
            b_xmin, b_ymin, b_xmax, b_ymax = _polyline_aabb(all_c_pts)
            b_xmid, b_ymid = 0.5 * (b_xmin + b_xmax), 0.5 * (b_ymin + b_ymax)

            flow_uv_s = cv_geom_uv if kind_s == "check_valve" else None
            if kind_s == "check_valve" and flow_uv_s is None:
                flow_uv_s = (1.0, 0.0)

            components.append(
                _ComponentRec(
                    comp_id=f"comp_{len(components) + 1}",
                    handle=eh,
                    handles=extra_handles,
                    tag=tag_s or eh,
                    kind=kind_s,
                    subkind=sub_s,
                    block_name=None,
                    layer=layer,
                    center_xy=(b_xmid, b_ymid),
                    bbox=(b_xmin, b_ymin, b_xmax, b_ymax),
                    flow_dir_uv=flow_uv_s,
                    candidate_ports=[
                        (b_xmin, b_ymid),
                        (b_xmax, b_ymid),
                        (b_xmid, b_ymin),
                        (b_xmid, b_ymax),
                    ],
                    contour_polylines=extra_polys,
                )
            )
            consumed_handles.update(extra_handles)
            continue

        # Untaggable small closed 3-vertex triangle (`<= 12 mm`) -> candidate inline flow arrow!
        if dt in {"LWPOLYLINE", "POLYLINE"} and len(pieces) == 3 and max(w, h) <= 12.0:
            uniq3: list[tuple[float, float]] = []
            for p in pts_flat[:-1]:
                if not uniq3 or hypot(p[0] - uniq3[-1][0], p[1] - uniq3[-1][1]) > 1e-3:
                    uniq3.append(p)
            if len(uniq3) == 3:
                tri_a = _triangle_apex_info(uniq3)
                if tri_a is not None:
                    flow_arrows.append(_FlowArrow(handle=eh, xy=tri_a[0], dir_uv=tri_a[2]))
                    consumed_handles.add(eh)
                    continue

    # Absorb internal detail segments strictly contained inside standalone component bounding boxes
    standalone_comps = [c for c in components if c.block_name is None]
    if standalone_comps:
        for ent in msp_curves:
            eh = str(ent.dxf.handle).upper()
            if eh in consumed_handles:
                continue
            pieces = _sample_cached(ent, eh)
            if not pieces:
                continue
            pts_e = [pt for p_pts, _ in pieces for pt in p_pts]
            ex0, ey0, ex1, ey1 = _polyline_aabb(pts_e)
            for sc in standalone_comps:
                sx0, sy0, sx1, sy1 = sc.bbox
                if (
                    ex0 >= sx0 - 0.5
                    and ey0 >= sy0 - 0.5
                    and ex1 <= sx1 + 0.5
                    and ey1 <= sy1 + 0.5
                ):
                    sc.handles.append(eh)
                    consumed_handles.add(eh)
                    break

    # 6. Collect raw conductor curve pieces & detect open V-shaped 2-segment inline flow arrowheads
    raw_pieces: list[_RawCurvePiece] = []
    poly_group_seq = 0
    open_v_poly_candidates: list[tuple[str, list[tuple[float, float]]]] = []
    layer_lt_cache: dict[str, str] = {}

    fast_layer_lt_map = getattr(doc, "_fast_layer_lt", None)

    for ent in msp_curves:
        dt = ent.dxftype()
        eh = ent.handle if is_fast_doc else str(ent.dxf.handle).upper()
        if eh in consumed_handles:
            continue
        layer = ent._layer if is_fast_doc else str(ent.dxf.get("layer", "0") or "0")
        if _is_conductor_ignore_layer(layer):
            continue
        if dt == "LINE":
            s_pt, e_pt = ent.dxf.start, ent.dxf.end
            lx1, ly1, lx2, ly2 = float(s_pt.x), float(s_pt.y), float(e_pt.x), float(e_pt.y)
            if (lx2 - lx1) * (lx2 - lx1) + (ly2 - ly1) * (ly2 - ly1) <= 1e-12:
                continue
            if fast_layer_lt_map is not None:
                ent_lt = ent._linetype
                lt = fast_layer_lt_map.get(layer.upper(), "CONTINUOUS") if ent_lt in {"BYLAYER", ""} else ent_lt
            else:
                lt = _resolve_linetype(doc, ent, layer, layer_lt_cache)
            poly_group_seq += 1
            raw_pieces.append(
                _RawCurvePiece(
                    handle=eh,
                    dxftype="LINE",
                    layer=layer,
                    linetype=lt,
                    points=[(lx1, ly1), (lx2, ly2)],
                    arc_meta=None,
                    poly_group_id=None,
                    poly_seg_index=0,
                )
            )
            continue

        pieces = _sample_cached(ent, eh)
        if not pieces:
            continue
        lt = _resolve_linetype(doc, ent, layer, layer_lt_cache)

        # Check if a 3-vertex open LWPOLYLINE / POLYLINE is a small V-shaped inline flow arrowhead
        if dt in {"LWPOLYLINE", "POLYLINE"} and len(pieces) == 2 and pieces[0][1] is None and pieces[1][1] is None:
            p_a = pieces[0][0][0]
            p_tip = pieces[0][0][-1]
            p_b = pieces[1][0][-1]
            la = hypot(p_tip[0] - p_a[0], p_tip[1] - p_a[1])
            lb = hypot(p_tip[0] - p_b[0], p_tip[1] - p_b[1])
            if 1.0 <= min(la, lb) and max(la, lb) <= 10.0 and max(la, lb) / min(la, lb) <= 1.65:
                ua = _normalize_uv(p_a[0] - p_tip[0], p_a[1] - p_tip[1])
                ub = _normalize_uv(p_b[0] - p_tip[0], p_b[1] - p_tip[1])
                if ua is not None and ub is not None:
                    cos_ang = ua[0] * ub[0] + ua[1] * ub[1]
                    if cos(radians(95.0)) <= cos_ang <= cos(radians(18.0)):
                        open_v_poly_candidates.append((eh, [p_a, p_tip, p_b]))

        poly_group_seq += 1
        for seg_idx, (pts_p, arc_m) in enumerate(pieces):
            raw_pieces.append(
                _RawCurvePiece(
                    handle=eh,
                    dxftype=dt,
                    layer=layer,
                    linetype=lt,
                    points=pts_p,
                    arc_meta=arc_m,
                    poly_group_id=poly_group_seq if len(pieces) > 1 else None,
                    poly_seg_index=seg_idx,
                )
            )

    drawing_input = None
    if (
        isinstance(dxf_path_or_doc, ezdxf.document.Drawing)
        and not _READONLY_PARSE_SCOPE.get()
        and len(raw_pieces) + len(components) + len(texts) <= 16384
    ):
        drawing_input = _drawing_topology_input(
            snap_tol, components, texts, raw_pieces, flow_arrows, solder_dots, open_v_poly_candidates
        )
        prior = getattr(_drawing_result, "last", None)
        if drawing_input is not None and prior is not None and prior[0]() is doc and prior[1] == drawing_input:
            return marshal.loads(prior[2])

    # Confirm V-shaped arrowheads (either 3-pt LWPOLYLINE or pair of short LINEs) using lazy spatial grids (O(S))
    v_arrow_handles: set[str] = set()
    v_seg_grid: UniformSpatialGrid2D | None = None
    v_comp_grid: UniformSpatialGrid2D | None = None
    v_segs: list[tuple[int, float, float, float, float]] = []
    is_long_piece: list[bool] = []

    def _ensure_v_seg_grid() -> tuple[UniformSpatialGrid2D, UniformSpatialGrid2D]:
        nonlocal v_seg_grid, v_comp_grid
        if v_seg_grid is None:
            is_long_piece[:] = [_polyline_cum_s(rp.points)[-1] > 12.0 for rp in raw_pieces]
            g_v = UniformSpatialGrid2D(grid_cell_size)
            for rp_idx, rp in enumerate(raw_pieces):
                for k in range(len(rp.points) - 1):
                    x1, y1 = rp.points[k]
                    x2, y2 = rp.points[k + 1]
                    sid_v = len(v_segs)
                    v_segs.append((rp_idx, x1, y1, x2, y2))
                    g_v.insert_segment(sid_v, x1, y1, x2, y2)
            v_seg_grid = g_v
        if v_comp_grid is None:
            g_vc = UniformSpatialGrid2D(grid_cell_size)
            for c_i, c_rec in enumerate(components):
                bx0, by0, bx1, by1 = c_rec.bbox
                g_vc.insert_aabb(c_i, bx0 - snap_tol, by0 - snap_tol, bx1 + snap_tol, by1 + snap_tol)
            v_comp_grid = g_vc
        return (v_seg_grid, v_comp_grid)

    def _confirm_v_arrow_on_pipe(p_a: tuple[float, float], p_tip: tuple[float, float], p_b: tuple[float, float], excl_handles: set[str]) -> tuple[float, float] | None:
        m_tail = (0.5 * (p_a[0] + p_b[0]), 0.5 * (p_a[1] + p_b[1]))
        uv_bis = _normalize_uv(p_tip[0] - m_tail[0], p_tip[1] - m_tail[1])
        if uv_bis is None:
            return None
        gv, gvc = _ensure_v_seg_grid()
        leg_tol = 0.75 * snap_tol
        for p_leg in (p_a, p_b):
            for c_i in gvc.query_aabb(p_leg[0], p_leg[1], p_leg[0], p_leg[1]):
                if _dist_point_to_component(p_leg[0], p_leg[1], components[c_i]) <= snap_tol:
                    return None
            for sid_o in gv.query_point(p_leg[0], p_leg[1], leg_tol + 0.25):
                o_rp_idx, ox1, oy1, ox2, oy2 = v_segs[sid_o]
                if raw_pieces[o_rp_idx].handle in excl_handles:
                    continue
                d_l, _, _, _ = _pt_seg_proj(p_leg[0], p_leg[1], ox1, oy1, ox2, oy2)
                if d_l <= leg_tol:
                    return None
        tip_tol = max(1.5, snap_tol)
        for sid_h in gv.query_point(p_tip[0], p_tip[1], tip_tol + 0.25):
            h_rp_idx, x1, y1, x2, y2 = v_segs[sid_h]
            if not is_long_piece[h_rp_idx] or raw_pieces[h_rp_idx].handle in excl_handles:
                continue
            d_t, _, _, _ = _pt_seg_proj(p_tip[0], p_tip[1], x1, y1, x2, y2)
            if d_t <= tip_tol:
                uv_seg = _normalize_uv(x2 - x1, y2 - y1)
                if uv_seg is not None and abs(uv_bis[0] * uv_seg[0] + uv_bis[1] * uv_seg[1]) >= 0.88:
                    return uv_bis
        return None

    for eh_v, (pa, ptip, pb) in open_v_poly_candidates:
        uv_ok = _confirm_v_arrow_on_pipe(pa, ptip, pb, {eh_v})
        if uv_ok is not None:
            v_arrow_handles.add(eh_v)
            flow_arrows.append(_FlowArrow(handle=eh_v, xy=ptip, dir_uv=uv_ok))

    short_lines = [
        rp
        for rp in raw_pieces
        if rp.dxftype == "LINE"
        and rp.handle not in v_arrow_handles
        and 1.0
        <= (
            (rp.points[-1][0] - rp.points[0][0]) * (rp.points[-1][0] - rp.points[0][0])
            + (rp.points[-1][1] - rp.points[0][1]) * (rp.points[-1][1] - rp.points[0][1])
        )
        <= 100.0
    ]
    # Parallel horizontal or vertical strokes cannot form an open V.
    if (
        len(short_lines) >= 2
        and not all(rp.points[0][0] == rp.points[-1][0] for rp in short_lines)
        and not all(rp.points[0][1] == rp.points[-1][1] for rp in short_lines)
    ):
        # Fast 1.0 mm endpoint-cell collision check: skip grid construction if all short-line tips are isolated
        ep_occ: set[int] = set()
        has_near_tips = False
        for sl_rp in short_lines:
            for px_s, py_s in (sl_rp.points[0], sl_rp.points[-1]):
                ix_s = floor(px_s)
                iy_s = floor(py_s)
                for dx_s in (-1, 0, 1):
                    hx_s = (ix_s + dx_s) << 32
                    for dy_s in (-1, 0, 1):
                        if (hx_s | ((iy_s + dy_s) & 0xFFFFFFFF)) in ep_occ:
                            has_near_tips = True
                            break
                    if has_near_tips:
                        break
                ep_occ.add((ix_s << 32) | (iy_s & 0xFFFFFFFF))
                if has_near_tips:
                    break
            if has_near_tips:
                break

        if has_near_tips:
            sl_tip_grid = UniformSpatialGrid2D(2.0)
            for idx_sl, sl_rp in enumerate(short_lines):
                for p_end in (sl_rp.points[0], sl_rp.points[-1]):
                    sl_tip_grid.insert_aabb(idx_sl, p_end[0], p_end[1], p_end[0], p_end[1])

            for i in range(len(short_lines)):
                sl1 = short_lines[i]
                if sl1.handle in v_arrow_handles:
                    continue
                cand_js_sl: set[int] = set()
                for p_end in (sl1.points[0], sl1.points[-1]):
                    for j_c in sl_tip_grid.query_point(p_end[0], p_end[1], 0.4):
                        if j_c > i:
                            cand_js_sl.add(j_c)
                for j in sorted(cand_js_sl):
                    sl2 = short_lines[j]
                    if sl2.handle in v_arrow_handles:
                        continue
                    for tip1, tail1 in ((sl1.points[0], sl1.points[-1]), (sl1.points[-1], sl1.points[0])):
                        matched_pair = False
                        for tip2, tail2 in ((sl2.points[0], sl2.points[-1]), (sl2.points[-1], sl2.points[0])):
                            if hypot(tip1[0] - tip2[0], tip1[1] - tip2[1]) <= 0.35:
                                l1 = hypot(tip1[0] - tail1[0], tip1[1] - tail1[1])
                                l2 = hypot(tip2[0] - tail2[0], tip2[1] - tail2[1])
                                if max(l1, l2) / max(min(l1, l2), 1e-6) <= 1.65:
                                    ua = _normalize_uv(tail1[0] - tip1[0], tail1[1] - tip1[1])
                                    ub = _normalize_uv(tail2[0] - tip2[0], tail2[1] - tip2[1])
                                    if ua is not None and ub is not None:
                                        cos_ang = ua[0] * ub[0] + ua[1] * ub[1]
                                        if cos(radians(95.0)) <= cos_ang <= cos(radians(18.0)):
                                            ptip_m = (0.5 * (tip1[0] + tip2[0]), 0.5 * (tip1[1] + tip2[1]))
                                            uv_ok = _confirm_v_arrow_on_pipe(tail1, ptip_m, tail2, {sl1.handle, sl2.handle})
                                            if uv_ok is not None:
                                                v_arrow_handles.update({sl1.handle, sl2.handle})
                                                flow_arrows.append(_FlowArrow(handle=sl1.handle, xy=ptip_m, dir_uv=uv_ok))
                                                matched_pair = True
                                                break
                        if matched_pair:
                            break

    if v_arrow_handles:
        raw_pieces = [rp for rp in raw_pieces if rp.handle not in v_arrow_handles]

    # 7. Detect Jumper-Arc Bridges (`0.8..15.0 mm` radius, `~150°..210°` sweep, collinear neighbors + crossed transverse pipe)
    jumper_piece_indices: set[int] = set()
    jumper_bridges: list[dict[str, Any]] = []

    # Index all piece segments via Amanatides-Woo DDA only when jumper-arc candidates exist
    has_jumper_cand = any(
        rp.arc_meta is not None
        and 0.8 <= rp.arc_meta.radius <= 15.0
        and radians(135.0) <= rp.arc_meta.ccw_sweep_rad <= radians(215.0)
        for rp in raw_pieces
    )
    piece_seg_grid = UniformSpatialGrid2D(grid_cell_size)
    piece_segs: list[tuple[int, float, float, float, float]] = []
    if has_jumper_cand:
        for p_idx, rp in enumerate(raw_pieces):
            for k in range(len(rp.points) - 1):
                x1, y1 = rp.points[k]
                x2, y2 = rp.points[k + 1]
                sid = len(piece_segs)
                piece_segs.append((p_idx, x1, y1, x2, y2))
                piece_seg_grid.insert_segment(sid, x1, y1, x2, y2)

    for p_idx, rp in (enumerate(raw_pieces) if has_jumper_cand else ()):
        am = rp.arc_meta
        if am is None:
            continue
        if not (0.8 <= am.radius <= 15.0 and radians(135.0) <= am.ccw_sweep_rad <= radians(215.0)):
            continue
        chord_uv = _normalize_uv(am.x2 - am.x1, am.y2 - am.y1)
        if chord_uv is None:
            continue

        # Check collinear pipe segment at p1=(am.x1, am.y1) and p2=(am.x2, am.y2) via spatial index
        has_p1_collinear = False
        has_p2_collinear = False
        near_piece_idxs = {
            piece_segs[sid_n][0]
            for sid_n in (
                piece_seg_grid.query_point(am.x1, am.y1, snap_tol)
                | piece_seg_grid.query_point(am.x2, am.y2, snap_tol)
            )
        }
        for o_idx in near_piece_idxs:
            orp = raw_pieces[o_idx]
            if o_idx == p_idx or orp.arc_meta is not None and (
                0.8 <= orp.arc_meta.radius <= 15.0 and radians(135.0) <= orp.arc_meta.ccw_sweep_rad <= radians(215.0)
            ):
                continue
            o_start = orp.points[0]
            o_end = orp.points[-1]
            # Outgoing tangent at o_start, incoming tangent at o_end
            t_start = _normalize_uv(orp.points[1][0] - o_start[0], orp.points[1][1] - o_start[1])
            t_end = _normalize_uv(o_end[0] - orp.points[-2][0], o_end[1] - orp.points[-2][1])

            if hypot(o_end[0] - am.x1, o_end[1] - am.y1) <= snap_tol and t_end is not None:
                if abs(t_end[0] * chord_uv[0] + t_end[1] * chord_uv[1]) >= 0.85:
                    has_p1_collinear = True
            if hypot(o_start[0] - am.x1, o_start[1] - am.y1) <= snap_tol and t_start is not None:
                if abs(t_start[0] * chord_uv[0] + t_start[1] * chord_uv[1]) >= 0.85:
                    has_p1_collinear = True
            if hypot(o_start[0] - am.x2, o_start[1] - am.y2) <= snap_tol and t_start is not None:
                if abs(t_start[0] * chord_uv[0] + t_start[1] * chord_uv[1]) >= 0.85:
                    has_p2_collinear = True
            if hypot(o_end[0] - am.x2, o_end[1] - am.y2) <= snap_tol and t_end is not None:
                if abs(t_end[0] * chord_uv[0] + t_end[1] * chord_uv[1]) >= 0.85:
                    has_p2_collinear = True

        if not (has_p1_collinear and has_p2_collinear):
            continue

        # Check that straight chord (am.x1, am.y1)->(am.x2, am.y2) steps over a transverse pipe segment
        cand_sids = piece_seg_grid.query_aabb(
            min(am.x1, am.x2) - 0.5,
            min(am.y1, am.y2) - 0.5,
            max(am.x1, am.x2) + 0.5,
            max(am.y1, am.y2) + 0.5,
        )
        crossed_handles: set[str] = set()
        cross_xy: tuple[float, float] | None = None
        cdx, cdy = am.x2 - am.x1, am.y2 - am.y1
        clen = hypot(cdx, cdy)
        for sid in cand_sids:
            o_pidx, sx1, sy1, sx2, sy2 = piece_segs[sid]
            if o_pidx == p_idx or raw_pieces[o_pidx].handle == rp.handle:
                continue
            sdx, sdy = sx2 - sx1, sy2 - sy1
            slen = hypot(sdx, sdy)
            if slen <= 1e-6:
                continue
            uv_s = (sdx / slen, sdy / slen)
            # Transverse / perpendicular check
            if abs(uv_s[0] * chord_uv[0] + uv_s[1] * chord_uv[1]) > 0.75:
                continue
            denom = cdx * sdy - cdy * sdx
            if abs(denom) <= 1e-7 * clen * slen:
                continue
            rx, ry = sx1 - am.x1, sy1 - am.y1
            t_c = (rx * sdy - ry * sdx) / denom
            u_s = (rx * cdy - ry * cdx) / denom
            if 0.05 <= t_c <= 0.95 and -0.02 <= u_s <= 1.02:
                ix = am.x1 + t_c * cdx
                iy = am.y1 + t_c * cdy
                crossed_handles.add(raw_pieces[o_pidx].handle)
                if cross_xy is None:
                    cross_xy = (ix, iy)

        if crossed_handles and cross_xy is not None:
            jumper_piece_indices.add(p_idx)
            jumper_bridges.append(
                {
                    "id": f"jmp_{len(jumper_bridges) + 1}",
                    "handle": rp.handle,
                    "layer": rp.layer,
                    "p1": [round(am.x1, 4), round(am.y1, 4)],
                    "p2": [round(am.x2, 4), round(am.y2, 4)],
                    "center": [round(am.cx, 4), round(am.cy, 4)],
                    "radius": round(am.radius, 4),
                    "sweep_deg": round(degrees(am.ccw_sweep_rad), 2),
                    "crossed_handles": sorted(crossed_handles),
                    "crossing_xy": [round(cross_xy[0], 4), round(cross_xy[1], 4)],
                }
            )

    # 8. Merge contiguous non-jumper pieces of the same LWPOLYLINE / POLYLINE into continuous conductors
    merged_curves: list[tuple[str, str, str, str, list[tuple[float, float]]]] = []
    idx_rp = 0
    while idx_rp < len(raw_pieces):
        if idx_rp in jumper_piece_indices:
            idx_rp += 1
            continue
        rp0 = raw_pieces[idx_rp]
        if rp0.poly_group_id is None:
            merged_curves.append((rp0.handle, rp0.dxftype, rp0.layer, rp0.linetype, rp0.points))
            idx_rp += 1
            continue
        grp_id = rp0.poly_group_id
        acc_pts = list(rp0.points)
        idx_rp += 1
        while (
            idx_rp < len(raw_pieces)
            and idx_rp not in jumper_piece_indices
            and raw_pieces[idx_rp].poly_group_id == grp_id
        ):
            nxt_pts = raw_pieces[idx_rp].points
            if hypot(nxt_pts[0][0] - acc_pts[-1][0], nxt_pts[0][1] - acc_pts[-1][1]) <= 1e-4:
                acc_pts.extend(nxt_pts[1:])
                idx_rp += 1
            else:
                break
        merged_curves.append((rp0.handle, rp0.dxftype, rp0.layer, rp0.linetype, acc_pts))

    # 9. Inline Valve Splitting: split continuous conductors passing straight through inline "valve" / "check_valve" bboxes
    inline_valves = [c for c in components if c.kind in {"valve", "check_valve"}]
    inline_valve_grid: UniformSpatialGrid2D | None = None
    iv_xmin = iv_ymin = float("inf")
    iv_xmax = iv_ymax = float("-inf")
    if inline_valves:
        # Symbols normally span several pipe-grid cells. Coarser broad-phase
        # buckets retain exact AABB and clipping checks with fewer lookups.
        inline_valve_grid = UniformSpatialGrid2D(3.0 * grid_cell_size)
        for v_idx, vcomp in enumerate(inline_valves):
            vx0, vy0, vx1, vy1 = vcomp.bbox
            ex0 = vx0 + 1e-5 if vx1 - vx0 > 2e-5 else vx0
            ex1 = vx1 - 1e-5 if vx1 - vx0 > 2e-5 else vx1
            ey0 = vy0 + 1e-5 if vy1 - vy0 > 2e-5 else vy0
            ey1 = vy1 - 1e-5 if vy1 - vy0 > 2e-5 else vy1
            if ex0 < iv_xmin:
                iv_xmin = ex0
            if ey0 < iv_ymin:
                iv_ymin = ey0
            if ex1 > iv_xmax:
                iv_xmax = ex1
            if ey1 > iv_ymax:
                iv_ymax = ey1
            inline_valve_grid.insert_aabb(v_idx, ex0, ey0, ex1, ey1)

    valve_split_curves: list[tuple[str, str, str, str, str, list[tuple[float, float]]]] = []

    for c_seq, (eh, dt, layer, lt, pts) in enumerate(merged_curves):
        orig_key = f"orig_{c_seq}"
        if inline_valve_grid is None:
            valve_split_curves.append((orig_key, eh, dt, layer, lt, pts))
            continue
        aabb_c = _polyline_aabb(pts)
        if aabb_c[2] < iv_xmin or aabb_c[0] > iv_xmax or aabb_c[3] < iv_ymin or aabb_c[1] > iv_ymax:
            valve_split_curves.append((orig_key, eh, dt, layer, lt, pts))
            continue
        cand_v_idxs = inline_valve_grid.query_aabb(aabb_c[0], aabb_c[1], aabb_c[2], aabb_c[3])
        if not cand_v_idxs:
            valve_split_curves.append((orig_key, eh, dt, layer, lt, pts))
            continue

        hit_valves = [
            inline_valves[v_idx]
            for v_idx in sorted(cand_v_idxs)
            if not (
                aabb_c[2] <= inline_valves[v_idx].bbox[0] + 1e-5
                or aabb_c[0] >= inline_valves[v_idx].bbox[2] - 1e-5
                or aabb_c[3] <= inline_valves[v_idx].bbox[1] + 1e-5
                or aabb_c[1] >= inline_valves[v_idx].bbox[3] - 1e-5
            )
        ]
        if not hit_valves:
            valve_split_curves.append((orig_key, eh, dt, layer, lt, pts))
            continue

        cum_s = _polyline_cum_s(pts)
        total_len = cum_s[-1]
        if total_len <= 1e-5:
            continue
        cut_intervals: list[tuple[float, float, _ComponentRec]] = []

        for vcomp in hit_valves:
            vx0, vy0, vx1, vy1 = vcomp.bbox
            vw = max(vx1 - vx0, 1.0)
            vh = max(vy1 - vy0, 1.0)
            vcx, vcy = vcomp.center_xy

            # Find exact s intervals where polyline lies inside vcomp.bbox
            in_intervals: list[tuple[float, float]] = []
            cur_in_start: float | None = None
            for k in range(len(pts) - 1):
                ax, ay = pts[k]
                bx, by = pts[k + 1]
                s0 = cum_s[k]
                seg_l = cum_s[k + 1] - s0
                if seg_l <= 1e-9:
                    continue
                # Liang-Barsky clip of segment A->B against [vx0, vy0, vx1, vy1]
                dx, dy = bx - ax, by - ay
                t0, t1 = 0.0, 1.0
                clipped_ok = True
                for p_lb, q_lb in ((-dx, ax - vx0), (dx, vx1 - ax), (-dy, ay - vy0), (dy, vy1 - ay)):
                    if abs(p_lb) <= 1e-12:
                        if q_lb < -1e-9:
                            clipped_ok = False
                            break
                    else:
                        r_lb = q_lb / p_lb
                        if p_lb < 0.0:
                            if r_lb > t1:
                                clipped_ok = False
                                break
                            if r_lb > t0:
                                t0 = r_lb
                        else:
                            if r_lb < t0:
                                clipped_ok = False
                                break
                            if r_lb < t1:
                                t1 = r_lb
                if clipped_ok and t1 > t0 + 1e-9:
                    sa_i = s0 + t0 * seg_l
                    sb_i = s0 + t1 * seg_l
                    if cur_in_start is None:
                        cur_in_start = sa_i
                        cur_in_end = sb_i
                    elif sa_i <= cur_in_end + 1e-4:
                        cur_in_end = max(cur_in_end, sb_i)
                    else:
                        in_intervals.append((cur_in_start, cur_in_end))
                        cur_in_start, cur_in_end = sa_i, sb_i
            if cur_in_start is not None:
                in_intervals.append((cur_in_start, cur_in_end))

            for sa_v, sb_v in in_intervals:
                # Must enter from outside on one side and exit outside on the opposite side (not stopping at ports)
                if sa_v <= snap_tol or (total_len - sb_v) <= snap_tol:
                    continue
                p_in = _eval_polyline_at_s(pts, cum_s, sa_v)
                p_out = _eval_polyline_at_s(pts, cum_s, sb_v)
                if hypot(p_out[0] - p_in[0], p_out[1] - p_in[1]) < 0.35 * min(vw, vh):
                    continue
                # Verify line passes through the valve body center (avoids grazing handwheel stems)
                d_center, _, _, _ = _pt_seg_proj(vcx, vcy, p_in[0], p_in[1], p_out[0], p_out[1])
                if d_center <= max(snap_tol, 0.45 * min(vw, vh)):
                    cut_intervals.append((sa_v, sb_v, vcomp))

        if not cut_intervals:
            valve_split_curves.append((orig_key, eh, dt, layer, lt, pts))
            continue

        cut_intervals.sort(key=lambda item: item[0])
        merged_cuts: list[tuple[float, float]] = []
        for sa_v, sb_v, vcomp in cut_intervals:
            p_in = _eval_polyline_at_s(pts, cum_s, sa_v)
            p_out = _eval_polyline_at_s(pts, cum_s, sb_v)
            vcomp.explicit_ports.append(p_in)
            vcomp.explicit_ports.append(p_out)
            if not merged_cuts or sa_v > merged_cuts[-1][1] + 1e-4:
                merged_cuts.append((sa_v, sb_v))
            else:
                merged_cuts[-1] = (merged_cuts[-1][0], max(merged_cuts[-1][1], sb_v))

        cursor_s = 0.0
        sub_idx = 0
        for sa_v, sb_v in merged_cuts:
            if sa_v - cursor_s > 1e-4:
                sub_pts = _slice_polyline(pts, cum_s, cursor_s, sa_v)
                if len(sub_pts) >= 2:
                    valve_split_curves.append((f"{orig_key}_v{sub_idx}", eh, dt, layer, lt, sub_pts))
                    sub_idx += 1
            cursor_s = sb_v
        if total_len - cursor_s > 1e-4:
            sub_pts = _slice_polyline(pts, cum_s, cursor_s, total_len)
            if len(sub_pts) >= 2:
                valve_split_curves.append((f"{orig_key}_v{sub_idx}", eh, dt, layer, lt, sub_pts))

    # 10. Interior-Interior Crossing Analysis (before T-junction splitting so 4 true conductor endpoints are intact!)
    # Index all sampled sub-segments of `valve_split_curves` in a UniformSpatialGrid2D
    pre_curves: list[_ConductorRec] = []
    for okey, eh, dt, layer, lt, pts in valve_split_curves:
        if len(pts) == 2:
            (x0, y0), (x1, y1) = pts
            cs = [0.0, hypot(x1 - x0, y1 - y0)]
        else:
            cs = _polyline_cum_s(pts)
        if not isfinite(cs[-1]):
            raise ValueError(f"Non-finite P&ID conductor length for handle {eh!r}")
        if cs[-1] <= 1e-5:
            continue
        is_closed = len(pts) >= 4 and hypot(pts[-1][0] - pts[0][0], pts[-1][1] - pts[0][1]) <= 1e-4
        pre_curves.append(
            _ConductorRec(
                cond_id="",  # assigned after the junction split
                orig_group_key=okey,
                handle=eh,
                dxftype=dt,
                layer=layer,
                linetype=lt,
                is_signal=_is_signal_conductor(layer, lt),
                points=pts,
                cum_s=cs,
                length_mm=cs[-1],
                aabb=_polyline_aabb(pts),
                is_closed=is_closed,
            )
        )

    seg_grid = UniformSpatialGrid2D(grid_cell_size)
    seg_cells: dict[int, Any] = seg_grid._cells
    seg_inv = seg_grid._inv
    indexed_segs: list[tuple[int, int, float, float, float, float]] = []
    raw_pair_hits: dict[tuple[int, int], list[tuple[float, float, float, float]]] = defaultdict(list)

    sparse_splits = None if jumper_bridges else _sparse_pipe_splits(pre_curves, snap_tol)
    grid_curves = pre_curves if sparse_splits is None else ()
    for c_a, crec in enumerate(grid_curves):
        pts = crec.points
        for k_a in range(len(pts) - 1):
            ax1, ay1 = pts[k_a]
            ax2, ay2 = pts[k_a + 1]
            sid_a = len(indexed_segs)
            indexed_segs.append((c_a, k_a, ax1, ay1, ax2, ay2))
            ax_lo = (ax1 if ax1 <= ax2 else ax2) - 1e-4
            ax_hi = (ax2 if ax1 <= ax2 else ax1) + 1e-4
            ay_lo = (ay1 if ay1 <= ay2 else ay2) - 1e-4
            ay_hi = (ay2 if ay1 <= ay2 else ay1) + 1e-4
            if not seg_grid._oversized:
                ix0_s = floor(ax_lo * seg_inv)
                iy0_s = floor(ay_lo * seg_inv)
                ix1_s = floor(ax_hi * seg_inv)
                iy1_s = floor(ay_hi * seg_inv)
                if ix0_s == ix1_s and iy0_s == iy1_s:
                    k_s1 = (ix0_s << 32) | (iy0_s & 0xFFFFFFFF)
                    if k_s1 not in seg_cells:
                        cands: Iterable[int] = ()
                    else:
                        b_s1 = seg_cells[k_s1]
                        cands = b_s1 if type(b_s1) is list else (b_s1,)
                elif (ix1_s - ix0_s + 1) * (iy1_s - iy0_s + 1) <= 64:
                    cand_s_set: set[int] = set()
                    for ix_s in range(ix0_s, ix1_s + 1):
                        ix_s_hi = ix_s << 32
                        for iy_s in range(iy0_s, iy1_s + 1):
                            k_sm = ix_s_hi | (iy_s & 0xFFFFFFFF)
                            if k_sm in seg_cells:
                                b_sm = seg_cells[k_sm]
                                if type(b_sm) is list:
                                    cand_s_set.update(b_sm)
                                else:
                                    cand_s_set.add(b_sm)
                    cands = cand_s_set
                else:
                    cands = seg_grid.query_aabb(ax_lo, ay_lo, ax_hi, ay_hi)
            else:
                cands = seg_grid.query_aabb(ax_lo, ay_lo, ax_hi, ay_hi)
            seg_grid.insert_segment(sid_a, ax1, ay1, ax2, ay2)
            if not cands:
                continue
            dx1, dy1 = ax2 - ax1, ay2 - ay1
            len1 = crec.cum_s[k_a + 1] - crec.cum_s[k_a]
            if len1 <= 1e-7:
                continue
            for sid_b in cands:
                c_b, k_b, bx1, by1, bx2, by2 = indexed_segs[sid_b]
                if c_a == c_b:
                    continue
                if (bx1 < ax_lo and bx2 < ax_lo) or (bx1 > ax_hi and bx2 > ax_hi) or (by1 < ay_lo and by2 < ay_lo) or (by1 > ay_hi and by2 > ay_hi):
                    continue
                dx2, dy2 = bx2 - bx1, by2 - by1
                if (dy1 == 0.0 and dy2 == 0.0) or (dx1 == 0.0 and dx2 == 0.0):
                    continue
                cb_rec = pre_curves[c_b]
                len2 = cb_rec.cum_s[k_b + 1] - cb_rec.cum_s[k_b]
                if len2 <= 1e-7:
                    continue
                denom = dx1 * dy2 - dy1 * dx2
                if abs(denom) <= 1e-7 * len1 * len2:
                    continue
                rx, ry = bx1 - ax1, by1 - ay1
                t = (rx * dy2 - ry * dx2) / denom
                u = (rx * dy1 - ry * dx1) / denom
                if -1e-6 <= t <= 1.0 + 1e-6 and -1e-6 <= u <= 1.0 + 1e-6:
                    tc = min(max(t, 0.0), 1.0)
                    uc = min(max(u, 0.0), 1.0)
                    ix = ax1 + tc * dx1
                    iy = ay1 + tc * dy1
                    sa_hit = crec.cum_s[k_a] + tc * len1
                    sb_hit = cb_rec.cum_s[k_b] + uc * len2
                    pair = (c_b, c_a) if c_b < c_a else (c_a, c_b)
                    if c_b < c_a:
                        sa_hit, sb_hit = sb_hit, sa_hit
                    raw_pair_hits[pair].append((ix, iy, sa_hit, sb_hit))

    unbridged_crossings: list[dict[str, Any]] = []
    solder_split_params: dict[int, list[float]] = defaultdict(list)

    for (c_a, c_b), hits in raw_pair_hits.items():
        ca = pre_curves[c_a]
        cb = pre_curves[c_b]
        # Cluster nearby tessellation-vertex duplicate hits
        clustered: list[tuple[float, float, float, float]] = []
        for ix, iy, sa_h, sb_h in hits:
            if not any(hypot(ix - cx0, iy - cy0) <= max(0.5, 0.5 * snap_tol) for cx0, cy0, _, _ in clustered):
                clustered.append((ix, iy, sa_h, sb_h))

        for ix, iy, sa_h, sb_h in clustered:
            # Distance from (ix, iy) to all 4 conductor open endpoints must be > 1.5 * snap_tol_mm
            end_Check_pts: list[tuple[float, float]] = []
            if not ca.is_closed:
                end_Check_pts.extend((ca.points[0], ca.points[-1]))
            if not cb.is_closed:
                end_Check_pts.extend((cb.points[0], cb.points[-1]))
            if any(hypot(ix - ex, iy - ey) <= 1.5 * snap_tol for ex, ey in end_Check_pts):
                continue

            # Verify true transverse side-crossing (rejects tangential touch at an internal vertex)
            eps_s = min(max(0.25, 0.25 * snap_tol), 0.25 * min(ca.length_mm, cb.length_mm))
            pa_prev = _eval_polyline_at_s(ca.points, ca.cum_s, max(0.0, sa_h - eps_s))
            pa_next = _eval_polyline_at_s(ca.points, ca.cum_s, min(ca.length_mm, sa_h + eps_s))
            tb = _eval_polyline_tangent_at_s(cb.points, cb.cum_s, sb_h)
            side_prev = (pa_prev[0] - ix) * (-tb[1]) + (pa_prev[1] - iy) * tb[0]
            side_next = (pa_next[0] - ix) * (-tb[1]) + (pa_next[1] - iy) * tb[0]
            if side_prev * side_next > -1e-6:
                continue

            # Check explicit solder/junction dot within 1.5 * snap_tol_mm
            has_solder = any(hypot(ix - sx, iy - sy) <= 1.5 * snap_tol for sx, sy, _, _ in solder_dots)
            if has_solder:
                solder_split_params[c_a].append(sa_h)
                solder_split_params[c_b].append(sb_h)
                continue

            # Check if bridged by a jumper_bridge (should already be removed, double-guard here)
            is_bridged = any(
                hypot(ix - jb["crossing_xy"][0], iy - jb["crossing_xy"][1]) <= max(jb["radius"] + snap_tol, 2.0 * snap_tol)
                for jb in jumper_bridges
            )
            if is_bridged:
                continue

            # Signal wire crossing solid pipe hydraulically cannot cross-connect; pipe-pipe and signal-signal do
            if ca.is_signal != cb.is_signal:
                continue

            unbridged_crossings.append(
                {
                    "xy": [round(ix, 4), round(iy, 4)],
                    "x": round(ix, 4),
                    "y": round(iy, 4),
                    "cond_a": c_a,
                    "cond_b": c_b,
                    "handle": ca.handle,
                    "handles": [ca.handle, cb.handle] if ca.handle != cb.handle else [ca.handle],
                }
            )

    # 11. T-Junction Detection & Conductor Splitting
    # Protect jumper-bridge endpoints (`r=1.5mm <= snap_tol=2.0mm`) from welding onto the crossed pipe!
    t_split_params: dict[int, list[float]] = defaultdict(list) if sparse_splits is None else sparse_splits
    for c_idx, splits in solder_split_params.items():
        t_split_params[c_idx].extend(splits)

    _EMPTY_STR_SET: set[str] = set()
    has_jumpers = bool(jumper_bridges)

    def _jumper_blocked_crossed_handles(ex: float, ey: float, own_handle: str) -> set[str]:
        if not has_jumpers:
            return _EMPTY_STR_SET
        blocked: set[str] = set()
        for jb in jumper_bridges:
            crossed_hs = set(jb.get("crossed_handles") or ())
            if own_handle in crossed_hs:
                continue
            jp1, jp2 = jb["p1"], jb["p2"]
            if hypot(ex - float(jp1[0]), ey - float(jp1[1])) <= snap_tol or hypot(
                ex - float(jp2[0]), ey - float(jp2[1])
            ) <= snap_tol:
                blocked.update(crossed_hs)
        return blocked

    snap_tol_sq = snap_tol * snap_tol
    seen_t_ep: set[tuple[float, float]] = set()
    for c_a, ca in enumerate(grid_curves):
        if ca.is_closed:
            continue
        ca_is_line = len(ca.points) == 2
        for ep_xy in (ca.points[0], ca.points[-1]):
            if not has_jumpers and ca_is_line:
                if ep_xy in seen_t_ep:
                    continue
                seen_t_ep.add(ep_xy)
            ex, ey = ep_xy
            blocked_crossed = _jumper_blocked_crossed_handles(ex, ey, ca.handle)
            ex_lo, ex_hi = ex - snap_tol, ex + snap_tol
            ey_lo, ey_hi = ey - snap_tol, ey + snap_tol
            if not seg_grid._oversized:
                ix0_t = floor(ex_lo * seg_inv)
                iy0_t = floor(ey_lo * seg_inv)
                ix1_t = floor(ex_hi * seg_inv)
                iy1_t = floor(ey_hi * seg_inv)
                if ix0_t == ix1_t and iy0_t == iy1_t:
                    k_t1 = (ix0_t << 32) | (iy0_t & 0xFFFFFFFF)
                    if k_t1 not in seg_cells:
                        continue
                    b_t1 = seg_cells[k_t1]
                    cands_t: Iterable[int] = b_t1 if type(b_t1) is list else (b_t1,)
                else:
                    cand_t_set: set[int] = set()
                    for ix_t in range(ix0_t, ix1_t + 1):
                        ix_t_hi = ix_t << 32
                        for iy_t in range(iy0_t, iy1_t + 1):
                            k_tm = ix_t_hi | (iy_t & 0xFFFFFFFF)
                            if k_tm in seg_cells:
                                b_tm = seg_cells[k_tm]
                                if type(b_tm) is list:
                                    cand_t_set.update(b_tm)
                                else:
                                    cand_t_set.add(b_tm)
                    if not cand_t_set:
                        continue
                    cands_t = cand_t_set
            else:
                cands_t = seg_grid.query_point(ex, ey, snap_tol)
                if not cands_t:
                    continue
            best_by_curve: dict[int, tuple[float, float]] = {}
            for sid in cands_t:
                c_b, k_b, bx1, by1, bx2, by2 = indexed_segs[sid]
                if c_b == c_a:
                    continue
                if (bx1 < ex_lo and bx2 < ex_lo) or (bx1 > ex_hi and bx2 > ex_hi) or (by1 < ey_lo and by2 < ey_lo) or (by1 > ey_hi and by2 > ey_hi):
                    continue
                cb = pre_curves[c_b]
                if not cb.is_closed and cb.length_mm <= 2.0 * snap_tol:
                    continue
                if blocked_crossed and cb.handle in blocked_crossed:
                    continue
                if not cb.is_closed and len(cb.points) == 2:
                    if (ex - bx1) * (ex - bx1) + (ey - by1) * (ey - by1) <= snap_tol_sq:
                        continue
                    if (ex - bx2) * (ex - bx2) + (ey - by2) * (ey - by2) <= snap_tol_sq:
                        continue
                d_p, _, _, t_seg = _pt_seg_proj(ex, ey, bx1, by1, bx2, by2)
                if d_p <= snap_tol:
                    seg_len = cb.cum_s[k_b + 1] - cb.cum_s[k_b]
                    s_proj = cb.cum_s[k_b] + t_seg * seg_len
                    # Interior of cb check
                    if cb.is_closed or (s_proj > snap_tol and (cb.length_mm - s_proj) > snap_tol):
                        prev = best_by_curve.get(c_b)
                        if prev is None or d_p < prev[0]:
                            best_by_curve[c_b] = (d_p, s_proj)
            for c_b, (_, s_proj) in best_by_curve.items():
                t_split_params[c_b].append(s_proj)

    conductors: list[_ConductorRec] = []
    pre_to_first: dict[int, _ConductorRec] = {}
    for c_i, crec in enumerate(pre_curves):
        first_index = len(conductors)
        raw_splits = t_split_params.get(c_i)
        if not raw_splits:
            crec.cond_id = f"cond_{len(conductors) + 1}"
            conductors.append(crec)
        else:
            dedup_splits: list[float] = []
            for sv in sorted(raw_splits):
                if not dedup_splits or abs(sv - dedup_splits[-1]) > 0.5 * snap_tol:
                    dedup_splits.append(sv)
            cuts = [0.0, *dedup_splits, crec.length_mm]
            for idx_s in range(len(cuts) - 1):
                sub_pts = _slice_polyline(crec.points, crec.cum_s, cuts[idx_s], cuts[idx_s + 1])
                if len(sub_pts) < 2:
                    continue
                cs_sub = _polyline_cum_s(sub_pts)
                if cs_sub[-1] <= 1e-5:
                    continue
                cid = f"cond_{len(conductors) + 1}"
                conductors.append(
                    _ConductorRec(
                        cond_id=cid,
                        orig_group_key=crec.orig_group_key,
                        handle=crec.handle,
                        dxftype=crec.dxftype,
                        layer=crec.layer,
                        linetype=crec.linetype,
                        is_signal=crec.is_signal,
                        points=sub_pts,
                        cum_s=cs_sub,
                        length_mm=cs_sub[-1],
                        aabb=_polyline_aabb(sub_pts),
                        is_closed=False,
                    )
                )
        if unbridged_crossings and first_index < len(conductors):
            pre_to_first[c_i] = conductors[first_index]

    # 12. Endpoint Snapping into Topological Graph Nodes (Spatial Hash Grid + Union-Find)
    # Collect all endpoints: (x, y, kind_ref, ref_idx, end_slot)
    ep_records: list[tuple[float, float, str, int, int]] = []
    for idx_c, cond in enumerate(conductors):
        ep_records.append((cond.points[0][0], cond.points[0][1], "cond", idx_c, 0))
        ep_records.append((cond.points[-1][0], cond.points[-1][1], "cond", idx_c, 1))
    for idx_j, jb in enumerate(jumper_bridges):
        ep_records.append((float(jb["p1"][0]), float(jb["p1"][1]), "jmp", idx_j, 0))
        ep_records.append((float(jb["p2"][0]), float(jb["p2"][1]), "jmp", idx_j, 1))

    n_ep = len(ep_records)
    uf_parent = list(range(n_ep))

    def _uf_find(a: int) -> int:
        while uf_parent[a] != a:
            uf_parent[a] = uf_parent[uf_parent[a]]
            a = uf_parent[a]
        return a

    def _uf_union(a: int, b: int) -> None:
        ra, rb = _uf_find(a), _uf_find(b)
        if ra != rb:
            uf_parent[rb] = ra

    def _ep_handle_and_blocked(ep_idx: int) -> tuple[str, set[str]]:
        ex, ey, rk, ridx, _ = ep_records[ep_idx]
        if rk == "jmp":
            jb = jumper_bridges[ridx]
            return (str(jb["handle"]), set(jb.get("crossed_handles") or ()))
        c_h = conductors[ridx].handle
        return (c_h, _jumper_blocked_crossed_handles(ex, ey, c_h))

    ep_meta = (
        [_ep_handle_and_blocked(idx_e) for idx_e in range(n_ep)]
        if has_jumpers
        else None
    )

    ep_inv = 1.0 / max(snap_tol, 1e-3)
    ep_tol_sq = snap_tol * snap_tol
    ep_buckets: dict[int, int | list[int]] = {}
    row_clusters = None if has_jumpers else _separated_row_clusters(ep_records, snap_tol)
    for e_i, (ex, ey, _, _, _) in enumerate(ep_records if row_clusters is None else ()):
        gx_e = floor(ex * ep_inv)
        gy_e = floor(ey * ep_inv)
        if ep_meta is not None:
            hi, blocked_i = ep_meta[e_i]
            for dx_e in (-1, 0, 1):
                hx_hi = (gx_e + dx_e) << 32
                for dy_e in (-1, 0, 1):
                    k_nb = hx_hi | ((gy_e + dy_e) & 0xFFFFFFFF)
                    if k_nb not in ep_buckets:
                        continue
                    bkt_e = ep_buckets[k_nb]
                    if type(bkt_e) is list:
                        for e_j in bkt_e:
                            hj, blocked_j = ep_meta[e_j]
                            if hj in blocked_i or hi in blocked_j:
                                continue
                            ox, oy, _, _, _ = ep_records[e_j]
                            if (ex - ox) * (ex - ox) + (ey - oy) * (ey - oy) <= ep_tol_sq:
                                _uf_union(e_i, e_j)
                    else:
                        e_j = bkt_e
                        hj, blocked_j = ep_meta[e_j]
                        if hj not in blocked_i and hi not in blocked_j:
                            ox, oy, _, _, _ = ep_records[e_j]
                            if (ex - ox) * (ex - ox) + (ey - oy) * (ey - oy) <= ep_tol_sq:
                                _uf_union(e_i, e_j)
        else:
            for dx_e in (-1, 0, 1):
                hx_hi = (gx_e + dx_e) << 32
                for dy_e in (-1, 0, 1):
                    k_nb = hx_hi | ((gy_e + dy_e) & 0xFFFFFFFF)
                    if k_nb not in ep_buckets:
                        continue
                    bkt_e = ep_buckets[k_nb]
                    if type(bkt_e) is list:
                        for e_j in bkt_e:
                            ox, oy, _, _, _ = ep_records[e_j]
                            if (ex - ox) * (ex - ox) + (ey - oy) * (ey - oy) <= ep_tol_sq:
                                _uf_union(e_i, e_j)
                    else:
                        e_j = bkt_e
                        ox, oy, _, _, _ = ep_records[e_j]
                        if (ex - ox) * (ex - ox) + (ey - oy) * (ey - oy) <= ep_tol_sq:
                            _uf_union(e_i, e_j)
        k_self = (gx_e << 32) | (gy_e & 0xFFFFFFFF)
        if k_self not in ep_buckets:
            ep_buckets[k_self] = e_i
        else:
            prev_e = ep_buckets[k_self]
            if type(prev_e) is list:
                prev_e.append(e_i)
            else:
                ep_buckets[k_self] = [prev_e, e_i]

    if row_clusters is None:
        clusters: dict[int, list[int]] = defaultdict(list)
        for e_i in range(n_ep):
            clusters[_uf_find(e_i)].append(e_i)
    else:
        clusters = row_clusters

    # Index all P&ID components by expanded AABB `(min_x - snap_tol .. max_x + snap_tol)` for O(1) port attachment
    comp_grid: UniformSpatialGrid2D | None = None
    comp_ext_bboxes: list[tuple[float, float, float, float]] = []
    if components:
        comp_grid = UniformSpatialGrid2D(2.5 * grid_cell_size)
        for c_idx_g, comp_g in enumerate(components):
            bx0, by0, bx1, by1 = comp_g.bbox
            for epx, epy in comp_g.explicit_ports:
                if epx < bx0:
                    bx0 = epx
                elif epx > bx1:
                    bx1 = epx
                if epy < by0:
                    by0 = epy
                elif epy > by1:
                    by1 = epy
            eb0, eb1, eb2, eb3 = bx0 - snap_tol, by0 - snap_tol, bx1 + snap_tol, by1 + snap_tol
            comp_ext_bboxes.append((eb0, eb1, eb2, eb3))
            comp_grid.insert_aabb(c_idx_g, eb0, eb1, eb2, eb3)

    comp_cells = comp_grid._cells if comp_grid is not None else None
    comp_inv = comp_grid._inv if comp_grid is not None else 1.0
    comp_has_oversized = bool(comp_grid._oversized) if comp_grid is not None else False
    raw_dict_get = dict.get
    rounded = _RoundedCoordinates()

    node_dicts: list[dict[str, Any]] = []
    node_by_id: dict[str, dict[str, Any]] = {}
    ep_to_node_id: list[str] = [""] * n_ep

    for root_i in sorted(clusters.keys()):
        member_idxs = clusters[root_i]
        nid = f"node_{len(node_dicts) + 1}"
        n_mem = len(member_idxs)
        if n_mem == 1:
            m0 = member_idxs[0]
            mx, my = ep_records[m0][0], ep_records[m0][1]
            cl_xmin = cl_xmax = mx
            cl_ymin = cl_ymax = my
            ep_to_node_id[m0] = nid
            _, _, rk0, ridx0, _ = ep_records[m0]
            if rk0 == "cond":
                c_obj0 = conductors[ridx0]
                cond_ids_n = [c_obj0.cond_id]
                handles_n = [c_obj0.handle]
            else:
                cond_ids_n = []
                handles_n = [jumper_bridges[ridx0]["handle"]]
        else:
            if n_mem == 2:
                x0, y0 = ep_records[member_idxs[0]][:2]
                x1, y1 = ep_records[member_idxs[1]][:2]
                mx, my = (x0 + x1) / 2.0, (y0 + y1) / 2.0
                cl_xmin, cl_xmax = (x0, x1) if x0 < x1 else (x1, x0)
                cl_ymin, cl_ymax = (y0, y1) if y0 < y1 else (y1, y0)
            else:
                xs = [ep_records[m][0] for m in member_idxs]
                ys = [ep_records[m][1] for m in member_idxs]
                mx, my = sum(xs) / n_mem, sum(ys) / n_mem
                cl_xmin, cl_xmax = min(xs), max(xs)
                cl_ymin, cl_ymax = min(ys), max(ys)
            cond_ids_n = []
            handles_n = []
            for m in member_idxs:
                ep_to_node_id[m] = nid
                _, _, rk, ridx, _ = ep_records[m]
                if rk == "cond":
                    c_obj = conductors[ridx]
                    cond_ids_n.append(c_obj.cond_id)
                    if c_obj.handle not in handles_n:
                        handles_n.append(c_obj.handle)
                else:
                    jh = jumper_bridges[ridx]["handle"]
                    if jh not in handles_n:
                        handles_n.append(jh)

        rx_n = rounded[mx]
        ry_n = rounded[my]

        # Attach candidate components from spatial grid within snap_tol_mm of any clustered endpoint or node center
        attached_comps: list[str] = []
        if comp_grid is not None:
            assert comp_cells is not None
            if not comp_has_oversized and (
                n_mem == 1
                or (
                    floor(cl_xmin * comp_inv) == floor(cl_xmax * comp_inv)
                    and floor(cl_ymin * comp_inv) == floor(cl_ymax * comp_inv)
                )
            ):
                k_comp_cell = (floor(cl_xmin * comp_inv) << 32) | (floor(cl_ymin * comp_inv) & 0xFFFFFFFF)
                raw_bkt = raw_dict_get(comp_cells, k_comp_cell)
                if raw_bkt is None:
                    cand_iter: Sequence[int] = ()
                elif type(raw_bkt) is list:
                    # Component boxes are inserted once, in index order.
                    cand_iter = raw_bkt
                else:
                    cand_iter = (raw_bkt,)
            else:
                cand_set_c = comp_grid.query_aabb(cl_xmin, cl_ymin, cl_xmax, cl_ymax)
                cand_iter = sorted(cand_set_c) if cand_set_c else ()

            for c_idx_hit in cand_iter:
                eb0, eb1, eb2, eb3 = comp_ext_bboxes[c_idx_hit]
                if cl_xmax < eb0 or cl_xmin > eb2 or cl_ymax < eb1 or cl_ymin > eb3:
                    continue
                comp = components[c_idx_hit]
                d_min = _dist_point_to_component(mx, my, comp)
                if n_mem > 1 and d_min > snap_tol:
                    for m in member_idxs:
                        d_m = _dist_point_to_component(ep_records[m][0], ep_records[m][1], comp)
                        if d_m < d_min:
                            d_min = d_m
                            if d_min <= snap_tol:
                                break
                if d_min <= snap_tol:
                    attached_comps.append(comp.comp_id)
                    comp.resolved_ports.append(
                        {
                            "id": f"{comp.comp_id}_p{len(comp.resolved_ports) + 1}",
                            "xy": [rx_n, ry_n],
                            "node_id": nid,
                        }
                    )

        is_solder = bool(solder_dots) and any(hypot(mx - sx, my - sy) <= 1.5 * snap_tol for sx, sy, _, _ in solder_dots)
        nd = {
            "id": nid,
            "xy": [rx_n, ry_n],
            "x": rx_n,
            "y": ry_n,
            "degree": len(member_idxs),
            "conductor_ids": cond_ids_n,
            "handles": handles_n,
            "attached_component_ids": attached_comps,
            "is_t_junction": len(member_idxs) >= 3 and not is_solder,
            "is_solder_junction": is_solder,
            "net_ids": [],
        }
        node_dicts.append(nd)
        node_by_id[nid] = nd

    # Assign node_start / node_end to conductors & jumper_bridges
    ep_cursor = 0
    for cond in conductors:
        cond.node_start = ep_to_node_id[ep_cursor]
        cond.node_end = ep_to_node_id[ep_cursor + 1]
        ep_cursor += 2
    for jb in jumper_bridges:
        jb["node_1"] = ep_to_node_id[ep_cursor]
        jb["node_2"] = ep_to_node_id[ep_cursor + 1]
        ep_cursor += 2

    # Populate fallback boundary/explicit ports on components even if no conductor attached yet
    for comp in components:
        if not comp.resolved_ports:
            base_pts = comp.explicit_ports if comp.explicit_ports else comp.candidate_ports[:4]
            if not comp.explicit_ports and comp.candidate_origin is not None:
                ox, oy = comp.candidate_origin
                base_pts = [(ox + rx, oy + ry) for rx, ry in base_pts]
            for px, py in base_pts:
                comp.resolved_ports.append(
                    {
                        "id": f"{comp.comp_id}_p{len(comp.resolved_ports) + 1}",
                        "xy": [round(px, 4), round(py, 4)],
                        "node_id": None,
                    }
                )

    # 13. Build Connected Pipe Nets (across shared pipe nodes & jumper bridges; do NOT merge signal lines into process pipes, and do NOT merge across component interiors!)
    cond_uf = list(range(len(conductors)))

    def _c_find(a: int) -> int:
        while cond_uf[a] != a:
            cond_uf[a] = cond_uf[cond_uf[a]]
            a = cond_uf[a]
        return a

    def _c_union(a: int, b: int) -> None:
        ra, rb = _c_find(a), _c_find(b)
        if ra != rb:
            cond_uf[rb] = ra

    node_to_cond_idxs: dict[str, list[int]] = defaultdict(list)
    for idx_c, cond in enumerate(conductors):
        node_to_cond_idxs[cond.node_start].append(idx_c)
        if cond.node_end != cond.node_start:
            node_to_cond_idxs[cond.node_end].append(idx_c)

    for nid, c_idxs in node_to_cond_idxs.items():
        # If multiple conductors meet at the exact same graph node (and same signal/process class), merge them
        if len(c_idxs) == 1:
            continue
        if len(c_idxs) == 2:
            i, j = c_idxs
            if conductors[i].is_signal == conductors[j].is_signal:
                _c_union(i, j)
            continue
        proc_idxs = [i for i in c_idxs if not conductors[i].is_signal]
        sig_idxs = [i for i in c_idxs if conductors[i].is_signal]
        for grp in (proc_idxs, sig_idxs):
            for k in range(1, len(grp)):
                _c_union(grp[0], grp[k])

    # Also bridge collinear conductors across jumper_bridges!
    for jb in jumper_bridges:
        n1_c = [i for i in node_to_cond_idxs.get(jb["node_1"], ()) if not conductors[i].is_signal]
        n2_c = [i for i in node_to_cond_idxs.get(jb["node_2"], ()) if not conductors[i].is_signal]
        if not n1_c:
            n1_c = list(node_to_cond_idxs.get(jb["node_1"], ()))
        if not n2_c:
            n2_c = list(node_to_cond_idxs.get(jb["node_2"], ()))
        if n1_c and n2_c:
            _c_union(n1_c[0], n2_c[0])

    # 14. Associate Stream Labels & Flow Arrows with Conductors (lazy spatial grid built only when arrows/stream texts exist)
    unbound_stream_texts = [ti for ti in stream_text_candidates if not ti.bound_to_component]
    post_seg_grid: UniformSpatialGrid2D | None = None
    post_segs: list[tuple[int, int, float, float, float, float]] = []
    if flow_arrows or unbound_stream_texts:
        post_seg_grid = UniformSpatialGrid2D(grid_cell_size)
        for idx_c, cond in enumerate(conductors):
            for k in range(len(cond.points) - 1):
                x1, y1 = cond.points[k]
                x2, y2 = cond.points[k + 1]
                sid = len(post_segs)
                post_segs.append((idx_c, k, x1, y1, x2, y2))
                post_seg_grid.insert_segment(sid, x1, y1, x2, y2)

    # Attach inline flow arrows to nearest conductor segment
    flow_arrow_dicts: list[dict[str, Any]] = []
    for fa in flow_arrows:
        assert post_seg_grid is not None
        fx, fy = fa.xy
        best_c: int | None = None
        best_d = float("inf")
        best_s = 0.0
        best_tan = (1.0, 0.0)
        for sid in post_seg_grid.query_point(fx, fy, max(6.0, 2.5 * snap_tol)):
            c_idx, k_seg, x1, y1, x2, y2 = post_segs[sid]
            d_a, _, _, t_a = _pt_seg_proj(fx, fy, x1, y1, x2, y2)
            if d_a <= max(5.0, 2.0 * snap_tol) and d_a < best_d:
                uv_seg = _normalize_uv(x2 - x1, y2 - y1)
                if uv_seg is not None and abs(uv_seg[0] * fa.dir_uv[0] + uv_seg[1] * fa.dir_uv[1]) >= 0.65:
                    best_d = d_a
                    best_c = c_idx
                    c_obj = conductors[c_idx]
                    best_s = c_obj.cum_s[k_seg] + t_a * (c_obj.cum_s[k_seg + 1] - c_obj.cum_s[k_seg])
                    best_tan = uv_seg
        if best_c is not None:
            c_obj = conductors[best_c]
            dot_dir = best_tan[0] * fa.dir_uv[0] + best_tan[1] * fa.dir_uv[1]
            hint = {
                "arrow_handle": fa.handle,
                "xy": [round(fx, 4), round(fy, 4)],
                "dir_uv": [round(fa.dir_uv[0], 4), round(fa.dir_uv[1], 4)],
                "forward_start_to_end": bool(dot_dir >= 0.0),
                "arc_s_mm": round(best_s, 4),
            }
            c_obj.flow_hints.append(hint)
            flow_arrow_dicts.append({**hint, "conductor_id": c_obj.cond_id})
        else:
            flow_arrow_dicts.append(
                {
                    "arrow_handle": fa.handle,
                    "xy": [round(fx, 4), round(fy, 4)],
                    "dir_uv": [round(fa.dir_uv[0], 4), round(fa.dir_uv[1], 4)],
                    "conductor_id": None,
                }
            )

    # Associate stream labels with conductors
    for ti in unbound_stream_texts:
        assert post_seg_grid is not None
        txt_clean = ti.text.strip()
        is_exp_stream = bool(_RE_EXPLICIT_STREAM.match(txt_clean))
        max_dist = max(15.0, 5.0 * ti.height) if is_exp_stream else max(12.0, 4.0 * ti.height)
        best_c_idx: int | None = None
        best_score = float("inf")
        t_rad = radians(ti.rotation_deg)
        t_uv = (cos(t_rad), sin(t_rad))
        half_span = 0.42 * max(ti.aabb[2] - ti.aabb[0], ti.height)
        t_pts = (
            (ti.cx - half_span * t_uv[0], ti.cy - half_span * t_uv[1]),
            (ti.cx, ti.cy),
            (ti.cx + half_span * t_uv[0], ti.cy + half_span * t_uv[1]),
        )
        q_rad = max_dist + half_span

        for sid in post_seg_grid.query_point(ti.cx, ti.cy, q_rad):
            c_idx, _, x1, y1, x2, y2 = post_segs[sid]
            c_cand = conductors[c_idx]
            if c_cand.is_signal and not is_exp_stream:
                continue
            dists_t = [_pt_seg_proj(px, py, x1, y1, x2, y2)[0] for px, py in t_pts]
            d_min_t = min(dists_t)
            if d_min_t <= max_dist:
                d_avg_t = (dists_t[0] + 2.0 * dists_t[1] + dists_t[2]) * 0.25
                uv_seg = _normalize_uv(x2 - x1, y2 - y1)
                align_cos = abs(uv_seg[0] * t_uv[0] + uv_seg[1] * t_uv[1]) if uv_seg is not None else 0.5
                straddle_pen = 0.0
                if uv_seg is not None and align_cos < 0.45:
                    s_left = (t_pts[0][0] - x1) * (-uv_seg[1]) + (t_pts[0][1] - y1) * uv_seg[0]
                    s_right = (t_pts[2][0] - x1) * (-uv_seg[1]) + (t_pts[2][1] - y1) * uv_seg[0]
                    if s_left * s_right < -0.25:
                        straddle_pen = 16.0
                orient_penalty = 0.0 if align_cos >= 0.60 else (3.2 if align_cos < 0.35 else 1.5)
                d_eff = d_avg_t if align_cos >= 0.60 else d_min_t
                score = d_eff + orient_penalty + straddle_pen + (12.0 if c_cand.is_signal else 0.0)
                if score < best_score:
                    best_score = score
                    best_c_idx = c_idx

        if best_c_idx is not None:
            c_target = conductors[best_c_idx]
            if is_exp_stream and txt_clean not in c_target.explicit_stream_labels:
                c_target.explicit_stream_labels.append(txt_clean)
            if txt_clean not in c_target.stream_labels:
                c_target.stream_labels.append(txt_clean)

    # Group conductors into net dicts
    net_groups: dict[int, list[int]] = defaultdict(list)
    for idx_c in range(len(conductors)):
        net_groups[_c_find(idx_c)].append(idx_c)

    net_dicts: list[dict[str, Any]] = []
    net_by_id: dict[str, dict[str, Any]] = {}

    jumpers_by_node: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for jb in jumper_bridges:
        jumpers_by_node[jb["node_1"]].append(jb)
        if jb["node_2"] != jb["node_1"]:
            jumpers_by_node[jb["node_2"]].append(jb)

    for root_c in sorted(net_groups.keys()):
        c_idxs = net_groups[root_c]
        nid_str = f"net_{len(net_dicts) + 1}"
        cond_ids = []
        cond_handles: list[str] = []
        node_ids_set: list[str] = []
        comp_ids_set: list[str] = []
        exp_labels: list[str] = []
        all_labels: list[str] = []
        flow_hints_net: list[dict[str, Any]] = []
        total_len = 0.0
        longest_c = conductors[c_idxs[0]]
        is_signal_net = True

        for i in c_idxs:
            c_obj = conductors[i]
            c_obj.net_id = nid_str
            total_len += c_obj.length_mm
            cond_ids.append(c_obj.cond_id)
            cond_handles.append(c_obj.handle)
            is_signal_net = is_signal_net and c_obj.is_signal
            if c_obj.length_mm > longest_c.length_mm:
                longest_c = c_obj
            for nd_id in (c_obj.node_start, c_obj.node_end):
                nd = node_by_id[nd_id]
                nd_nets = nd["net_ids"]
                # Each net is built in one pass. Repeated nodes therefore
                # already have this net at the tail of their memberships.
                if nd_nets and nd_nets[-1] == nid_str:
                    continue
                nd_nets.append(nid_str)
                node_ids_set.append(nd_id)
                comp_ids_set.extend(nd["attached_component_ids"])
            exp_labels.extend(c_obj.explicit_stream_labels)
            all_labels.extend(c_obj.stream_labels)
            if c_obj.flow_hints:
                flow_hints_net.extend(c_obj.flow_hints)

        if len(comp_ids_set) > 1:
            comp_ids_set = list(dict.fromkeys(comp_ids_set))
        if len(exp_labels) > 1:
            exp_labels = list(dict.fromkeys(exp_labels))
        if len(all_labels) > 1:
            all_labels = list(dict.fromkeys(all_labels))

        jmp_ids_net: list[str] = []
        if jumper_bridges:
            seen_jb_ids: set[str] = set()
            for nd_id in node_ids_set:
                for jb in jumpers_by_node.get(nd_id, ()):
                    jbid = jb["id"]
                    if jbid not in seen_jb_ids:
                        seen_jb_ids.add(jbid)
                        jb["net_id"] = nid_str
                        jmp_ids_net.append(jbid)
                        cond_handles.append(jb["handle"])
        if len(cond_handles) > 1:
            cond_handles = list(dict.fromkeys(cond_handles))

        # Exact curve midpoint of longest conductor (or chained 2-segment run) in this net
        lc_pts = longest_c.points
        if len(lc_pts) == 2:
            mid_xy = (0.5 * (lc_pts[0][0] + lc_pts[1][0]), 0.5 * (lc_pts[0][1] + lc_pts[1][1]))
        else:
            mid_xy = _eval_polyline_at_s(lc_pts, longest_c.cum_s, 0.5 * longest_c.length_mm)
        if len(c_idxs) == 2 and not jumper_bridges:
            c0, c1 = conductors[c_idxs[0]], conductors[c_idxs[1]]
            shared_n = {c0.node_start, c0.node_end} & {c1.node_start, c1.node_end}
            if len(shared_n) == 1:
                sn = next(iter(shared_n))
                if node_by_id[sn]["degree"] == 2 and not node_by_id[sn]["attached_component_ids"]:
                    p0 = list(reversed(c0.points)) if c0.node_start == sn else list(c0.points)
                    p1 = list(c1.points) if c1.node_start == sn else list(reversed(c1.points))
                    chain_pts = p0 + p1[1:]
                    chain_s = _polyline_cum_s(chain_pts)
                    mid_xy = _eval_polyline_at_s(chain_pts, chain_s, 0.5 * chain_s[-1])

        nd_rec = {
            "id": nid_str,
            "line_group_id": nid_str,
            "conductor_ids": cond_ids,
            "conductor_handles": cond_handles,
            "handles": cond_handles,
            "jumper_ids": jmp_ids_net,
            "node_ids": node_ids_set,
            "attached_component_ids": comp_ids_set,
            "explicit_stream_labels": exp_labels,
            "stream_labels": all_labels,
            "propagated_stream_labels": [],
            "is_instrument_signal": is_signal_net,
            "total_length_mm": rounded[total_len],
            "midpoint_xy": [rounded[mid_xy[0]], rounded[mid_xy[1]]],
            "flow_direction_hints": flow_hints_net,
        }
        net_dicts.append(nd_rec)
        net_by_id[nid_str] = nd_rec

    # Link component resolved_ports with net_ids
    comp_by_id: dict[str, _ComponentRec] = {c.comp_id: c for c in components}
    for comp in components:
        for prt in comp.resolved_ports:
            nd_id = prt.get("node_id")
            if nd_id and nd_id in node_by_id:
                n_nets = node_by_id[nd_id]["net_ids"]
                chosen = n_nets[0] if n_nets else None
                if len(n_nets) > 1:
                    for nid in n_nets:
                        if not net_by_id[nid]["is_instrument_signal"]:
                            chosen = nid
                            break
                prt["net_id"] = chosen
            else:
                prt["net_id"] = None

    # 15. Propagate Stream Labels & Line Group IDs Across 2-Port Inline Valves ("valve", "check_valve")
    inline_adj: dict[str, list[tuple[str, str]]] = defaultdict(list)  # net_id -> [(neighbor_net_id, valve_comp_id)]
    for comp in components:
        if comp.kind not in {"valve", "check_valve"}:
            continue
        conn_proc_nets: list[str] = []
        for prt in comp.resolved_ports:
            pnid = prt.get("net_id")
            if pnid and not net_by_id[pnid]["is_instrument_signal"] and pnid not in conn_proc_nets:
                conn_proc_nets.append(pnid)
        if len(conn_proc_nets) == 2:
            na, nb = conn_proc_nets
            inline_adj[na].append((nb, comp.comp_id))
            inline_adj[nb].append((na, comp.comp_id))

    # Assign logical `line_group_id` across 2-port inline valves
    visited_lg: set[str] = set()
    lg_idx = 0
    for nd_rec in net_dicts:
        nid0 = nd_rec["id"]
        if nid0 in visited_lg or nd_rec["is_instrument_signal"]:
            continue
        lg_idx += 1
        lg_id = f"line_{lg_idx}"
        q = deque([nid0])
        visited_lg.add(nid0)
        while q:
            cur = q.popleft()
            net_by_id[cur]["line_group_id"] = lg_id
            for nxt, _ in inline_adj.get(cur, ()):
                if nxt not in visited_lg:
                    visited_lg.add(nxt)
                    q.append(nxt)

    # Propagate unambiguous stream labels across 2-port inline valves into unlabelled adjacent nets
    changed = any(bool(nd_r["stream_labels"]) for nd_r in net_dicts) and bool(inline_adj)
    while changed:
        changed = False
        for nd_rec in net_dicts:
            if nd_rec["is_instrument_signal"] or nd_rec["stream_labels"]:
                continue
            cand_sets: list[tuple[str, ...]] = []
            for nb_id, _ in inline_adj.get(nd_rec["id"], ()):
                nb_lbls = tuple(net_by_id[nb_id]["stream_labels"])
                if nb_lbls and nb_lbls not in cand_sets:
                    cand_sets.append(nb_lbls)
            if len(cand_sets) == 1:
                nd_rec["stream_labels"] = list(cand_sets[0])
                nd_rec["propagated_stream_labels"] = list(cand_sets[0])
                changed = True

    # Attach net_id to unbridged_crossings now that nets are finalized
    for uc in unbridged_crossings:
        first_cond = pre_to_first.get(uc["cond_a"])
        net_a = first_cond.net_id if first_cond is not None else None
        uc["net_id"] = net_a or (net_dicts[0]["id"] if net_dicts else "net_0")

    # Serialize conductors and components cleanly
    conductor_dicts: list[dict[str, Any]] = []
    for cond in conductors:
        cpts = cond.points
        if len(cpts) == 2:
            mid_c = (0.5 * (cpts[0][0] + cpts[1][0]), 0.5 * (cpts[0][1] + cpts[1][1]))
        else:
            mid_c = _eval_polyline_at_s(cpts, cond.cum_s, 0.5 * cond.length_mm)
        conductor_dicts.append(
            {
                "id": cond.cond_id,
                "handle": cond.handle,
                "dxftype": cond.dxftype,
                "layer": cond.layer,
                "linetype": cond.linetype,
                "is_instrument_signal": cond.is_signal,
                "length_mm": rounded[cond.length_mm],
                "start_xy": [rounded[cpts[0][0]], rounded[cpts[0][1]]],
                "end_xy": [rounded[cpts[-1][0]], rounded[cpts[-1][1]]],
                "midpoint_xy": [rounded[mid_c[0]], rounded[mid_c[1]]],
                "node_start": cond.node_start,
                "node_end": cond.node_end,
                "net_id": cond.net_id,
                "explicit_stream_labels": cond.explicit_stream_labels,
                "stream_labels": cond.stream_labels,
                "flow_direction_hints": cond.flow_hints,
            }
        )

    component_dicts: list[dict[str, Any]] = []
    for comp in components:
        # Refine single equilateral-triangle check-valve apex direction along resolved inline pipe axis when tilted
        if (
            comp.kind == "check_valve"
            and len(comp.contour_polylines) == 1
            and not any(fk in comp.attribs for fk in ("FLOW_DIR", "FLOW_DIRECTION", "DIR", "DIRECTION"))
        ):
            proc_prts = [p for p in comp.resolved_ports if p.get("xy")]
            if len(proc_prts) >= 2:
                p0_xy = proc_prts[0]["xy"]
                p1_xy = proc_prts[1]["xy"]
                pipe_tan = _normalize_uv(float(p1_xy[0]) - float(p0_xy[0]), float(p1_xy[1]) - float(p0_xy[1]))
                if pipe_tan is not None:
                    pl0 = comp.contour_polylines[0]
                    is_cl_tri = len(pl0) >= 4 and hypot(pl0[-1][0] - pl0[0][0], pl0[-1][1] - pl0[0][1]) <= 1e-3
                    uniq_tri: list[tuple[float, float]] = []
                    for pt_t in (pl0[:-1] if is_cl_tri else pl0):
                        if not uniq_tri or hypot(pt_t[0] - uniq_tri[-1][0], pt_t[1] - uniq_tri[-1][1]) > 1e-3:
                            uniq_tri.append(pt_t)
                    if is_cl_tri and len(uniq_tri) == 3:
                        refined_uv = _triangle_apex_direction(uniq_tri, pipe_tangent_uv=pipe_tan)
                        if refined_uv is not None:
                            comp.flow_dir_uv = refined_uv

        c_xy_round = [rounded[comp.center_xy[0]], rounded[comp.center_xy[1]]]
        b0, b1, b2, b3 = comp.bbox
        component_dicts.append(
            {
                "id": comp.comp_id,
                "handle": comp.handle,
                "handles": comp.handles,
                "tag": comp.tag,
                "kind": comp.kind,
                "subkind": comp.subkind,
                "block_name": comp.block_name,
                "layer": comp.layer,
                "center_xy": c_xy_round,
                "center_mm": [c_xy_round[0], c_xy_round[1]],
                "bbox": [rounded[b0], rounded[b1], rounded[b2], rounded[b3]],
                "rotation_deg": rounded[comp.rotation_deg],
                "flow_dir_uv": (
                    [round(comp.flow_dir_uv[0], 6), round(comp.flow_dir_uv[1], 6)]
                    if comp.flow_dir_uv is not None
                    else None
                ),
                "ports": comp.resolved_ports,
                "attribs": comp.attribs,
            }
        )

    result = {
        "schema": PID_NETLIST_SCHEMA,
        "schema_version": PID_NETLIST_SCHEMA,
        "snap_tol_mm": snap_tol,
        "conductor_count": len(conductor_dicts),
        "component_count": len(component_dicts),
        "node_count": len(node_dicts),
        "net_count": len(net_dicts),
        "jumper_bridge_count": len(jumper_bridges),
        "conductors": conductor_dicts,
        "components": component_dicts,
        "jumper_bridges": jumper_bridges,
        "nodes": node_dicts,
        "nets": net_dicts,
        "flow_arrows": flow_arrow_dicts,
        "unbridged_crossings": unbridged_crossings,
    }
    # Cache only extraction. Verification always walks the supplied graph,
    # including any edits a caller made to its own copy. Keep one tolerance
    # per parsed file and one weakly identified drawing per worker.
    if (file_input or drawing_input is not None) and len(conductors) + len(components) <= 16384:
        frozen = marshal.dumps(result)
        if len(frozen) <= 4 * 1024 * 1024:
            if file_input:
                doc._netlist = (snap_tol, frozen)
            elif drawing_input is not None and len(drawing_input) <= 4 * 1024 * 1024:
                _drawing_result.last = (ref(doc), drawing_input, frozen)
    return result


# ---------------------------------------------------------------------------
# Topological & Hydraulic Verification (`verify_pid_netlist`)
# ---------------------------------------------------------------------------


def _core_stream_id(label: str) -> str | None:
    """Extract canonical stream identifier for distinct-stream cross-connection checks (ignoring pure pipe specs like `DN50`)."""
    s = label.strip().upper()
    if not s or _RE_PURE_PIPE_SPEC.match(s):
        return None
    # Strip trailing -DN50 / _DN100 / (DN50) size suffix while keeping stream code & number (e.g. PL-101-DN50 -> PL-101)
    s_core = re.sub(r"[-_ /\(]+DN\s*\d+\)?.*$", "", s).strip()
    return s_core or s


_HYDRAULIC_FEED = re.compile(r"FEED|SUPPLY|原料|进料|给料")
_HYDRAULIC_PRODUCT = re.compile(r"PRODUCT|STORAGE|DRAIN|VENT|FLARE|产品|成品|排污|放空|火炬")
_SUCTION_EXCLUSION = re.compile(r"PRODUCT|DRAIN|VENT|FLARE|产品|成品|排污|放空|火炬")


def _equipment_hydraulic_rank(comp: Mapping[str, Any]) -> float | None:
    """Return hydraulic source/sink role score (`> 0` source, `< 0` sink, `0` neutral vessel/reactor) for terminal components."""
    kind = str(comp.get("kind", ""))
    att = comp.get("attribs") or {}
    role_att = str(att.get("ROLE", "") or att.get("DIR", "")).upper()

    if role_att in {"SOURCE", "FEED", "IN", "INLET", "SUPPLY"}:
        return 3.0
    if role_att in {"SINK", "OUT", "OUTLET", "PRODUCT", "DISCHARGE_SINK", "DRAIN", "VENT"}:
        return -3.0

    if kind == "off_page_connector":
        tag = str(comp.get("tag") or "").upper()
        bname = str(comp.get("block_name") or "").upper()
        if tag.startswith(("FROM", "来自", "引自", "自界区")) or "FROM" in bname or "INLET" in tag or "FEED" in tag:
            return 3.0
        if tag.startswith(("TO", "去往", "接至", "至界区")) or "TO" in bname or "OUTLET" in tag or "SINK" in tag:
            return -3.0
        return None

    if kind != "equipment":
        return None

    sub = str(comp.get("subkind") or "").lower()
    tag = str(comp.get("tag") or "").upper()
    if sub in {"pump", "compressor", "blower"} or tag.startswith(("P-", "P_", "PM-", "PU-")):
        return 2.0
    if _HYDRAULIC_FEED.search(tag):
        return 1.5
    if _HYDRAULIC_PRODUCT.search(tag):
        return -1.5
    if sub == "heat_exchanger" or tag.startswith(("E-", "HX-", "HE-")):
        return 0.5
    return 0.0


def _make_violation(
    *,
    code: str,
    x: float,
    y: float,
    handle: str,
    handles: list[str],
    net_id: str,
    message: str,
) -> dict[str, Any]:
    dedup_h: list[str] = []
    if handle:
        dedup_h.append(handle)
    for h in handles:
        if h and h not in dedup_h:
            dedup_h.append(h)
    primary_h = dedup_h[0] if dedup_h else ""
    rx, ry = round(float(x), 4), round(float(y), 4)
    return {
        "code": code,
        "severity": "error",
        "xy": [rx, ry],
        "x": rx,
        "y": ry,
        "handle": primary_h,
        "handles": dedup_h,
        "net_id": net_id,
        "message": message,
        "box": [round(rx - 2.0, 3), round(ry - 2.0, 3), round(rx + 2.0, 3), round(ry + 2.0, 3)],
    }


def verify_pid_netlist(
    netlist_or_dxf: Mapping[str, Any] | str | Path | ezdxf.document.Drawing,
    *,
    snap_tol_mm: float = 2.0,
) -> dict[str, Any]:
    """Verify a P&ID topological netlist (or DXF directly) for 4 topological/hydraulic defect classes."""
    gc_was_enabled = gc.isenabled()
    if gc_was_enabled:
        gc.disable()
    try:
        return _verify_pid_netlist_impl(netlist_or_dxf, snap_tol_mm=snap_tol_mm)
    finally:
        if gc_was_enabled:
            gc.enable()


def _verify_pid_netlist_impl(
    netlist_or_dxf: Mapping[str, Any] | str | Path | ezdxf.document.Drawing,
    *,
    snap_tol_mm: float = 2.0,
) -> dict[str, Any]:
    if isinstance(netlist_or_dxf, Mapping) and netlist_or_dxf.get("schema") == PID_NETLIST_SCHEMA:
        netlist = dict(netlist_or_dxf)
        snap_tol = float(netlist.get("snap_tol_mm", snap_tol_mm))
    else:
        netlist = extract_pid_netlist(netlist_or_dxf, snap_tol_mm=snap_tol_mm)  # type: ignore[arg-type]
        snap_tol = float(netlist["snap_tol_mm"])

    conductors_list = netlist.get("conductors", ())
    components_list = netlist.get("components", ())
    nodes_list = netlist.get("nodes", ())
    nets_list = netlist.get("nets", ())
    jumpers_list = netlist.get("jumper_bridges", ())

    conductors_by_id: dict[str, Mapping[str, Any]] = {c["id"]: c for c in conductors_list}
    components_by_id: dict[str, Mapping[str, Any]] = {c["id"]: c for c in components_list}
    nodes_by_id: dict[str, Mapping[str, Any]] = {n["id"]: n for n in nodes_list}
    nets_by_id: dict[str, Mapping[str, Any]] = {n["id"]: n for n in nets_list}
    jumpers_by_id: dict[str, Mapping[str, Any]] = {j["id"]: j for j in jumpers_list}

    violations: list[dict[str, Any]] = []

    # -----------------------------------------------------------------------
    # 1. DANGLING_NET_END
    # -----------------------------------------------------------------------
    for node in nodes_list:
        if node.get("degree", 0) == 1 and not node.get("attached_component_ids"):
            cids = node.get("conductor_ids") or ()
            c_obj = conductors_by_id.get(cids[0]) if cids else None
            h_primary = str(c_obj["handle"]) if c_obj else (node["handles"][0] if node.get("handles") else "")
            net_id = str(c_obj["net_id"]) if c_obj else (node["net_ids"][0] if node.get("net_ids") else "net_0")
            nx, ny = float(node["x"]), float(node["y"])
            violations.append(
                _make_violation(
                    code="DANGLING_NET_END",
                    x=nx,
                    y=ny,
                    handle=h_primary,
                    handles=list(node.get("handles") or ([h_primary] if h_primary else [])),
                    net_id=net_id,
                    message=f"Open pipe/conductor endpoint at ({nx:.2f}, {ny:.2f}) mm is not connected to any P&ID component.",
                )
            )

    # -----------------------------------------------------------------------
    # 2. UNLABELLED_STREAM (O(N) pre-grouped by line_group_id)
    # -----------------------------------------------------------------------
    proc_nets_by_lg: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for n_item in nets_list:
        if not n_item.get("is_instrument_signal"):
            lg_key = str(n_item.get("line_group_id") or n_item["id"])
            proc_nets_by_lg[lg_key].append(n_item)

    stub_len_lim = 5.0 * snap_tol
    reported_line_groups: set[str] = set()
    for net in nets_list:
        if net.get("is_instrument_signal") or net.get("stream_labels"):
            continue
        # Ignore tiny stub segments < 5.0 * snap_tol_mm attached to an instrument
        net_len = float(net.get("total_length_mm", 0.0))
        if net_len < stub_len_lim:
            if any(
                cid in components_by_id and components_by_id[cid].get("kind") == "instrument"
                for cid in net.get("attached_component_ids", ())
            ):
                continue

        lg_id = str(net.get("line_group_id") or net["id"])
        if lg_id in reported_line_groups:
            continue
        reported_line_groups.add(lg_id)

        # Gather all nets in this unlabelled line_group so handles cover the full stream
        group_nets = proc_nets_by_lg[lg_id]
        if len(group_nets) == 1:
            primary_net = group_nets[0]
            all_handles = list(primary_net.get("conductor_handles", ()))
        else:
            primary_net = max(group_nets, key=lambda n: float(n.get("total_length_mm", 0.0)))
            all_handles = []
            seen_h_lg: set[str] = set()
            for gn in group_nets:
                for h in gn.get("conductor_handles", ()):
                    if h not in seen_h_lg:
                        seen_h_lg.add(h)
                        all_handles.append(h)
        mid_xy_p = primary_net["midpoint_xy"]
        mx, my = float(mid_xy_p[0]), float(mid_xy_p[1])
        h0 = all_handles[0] if all_handles else ""
        violations.append(
            _make_violation(
                code="UNLABELLED_STREAM",
                x=mx,
                y=my,
                handle=h0,
                handles=all_handles,
                net_id=str(primary_net["id"]),
                message=f"Process pipe stream {primary_net['id']} around ({mx:.2f}, {my:.2f}) mm has no stream/line label.",
            )
        )

    # -----------------------------------------------------------------------
    # 3. UNINTENDED_CROSS_CONNECTION (Case A: interior crossing, Case B: distinct stream labels meeting directly)
    # -----------------------------------------------------------------------
    for uc in netlist.get("unbridged_crossings", ()):
        ix, iy = float(uc["x"]), float(uc["y"])
        hs = list(uc.get("handles") or [])
        h0 = str(uc.get("handle") or (hs[0] if hs else ""))
        violations.append(
            _make_violation(
                code="UNINTENDED_CROSS_CONNECTION",
                x=ix,
                y=iy,
                handle=h0,
                handles=hs,
                net_id=str(uc.get("net_id") or "net_0"),
                message=f"Unbridged interior pipe crossing at ({ix:.2f}, {iy:.2f}) mm without jumper arc or junction dot.",
            )
        )

    # Case B: Pipe runs (or a single continuous conductor) carrying >= 2 distinct explicit stream labels without intervening valve/equipment
    for net in nets_list:
        if net.get("is_instrument_signal"):
            continue
        exp_net_lbls = net.get("explicit_stream_labels")
        if exp_net_lbls is not None and len(exp_net_lbls) < 2:
            continue
        net_cids = list(net.get("conductor_ids") or ())
        if not net_cids:
            continue

        # Map every explicit stream label on every conductor in this direct net to its canonical stream core
        distinct_cores: dict[str, list[str]] = defaultdict(list)  # core_id -> [cond_ids]
        for cid in net_cids:
            c_obj = conductors_by_id.get(cid)
            if c_obj is None:
                continue
            for raw_l in c_obj.get("explicit_stream_labels", ()):
                core = _core_stream_id(str(raw_l))
                if core is not None and cid not in distinct_cores[core]:
                    distinct_cores[core].append(cid)

        if len(distinct_cores) < 2:
            continue

        # Build node-conductor adjacency inside this direct net to locate the exact joining junction node
        node_adj_c: dict[str, list[str]] = defaultdict(list)
        for cid in net_cids:
            c_obj = conductors_by_id[cid]
            node_adj_c[str(c_obj["node_start"])].append(cid)
            if c_obj["node_end"] != c_obj["node_start"]:
                node_adj_c[str(c_obj["node_end"])].append(cid)
        for jid in net.get("jumper_ids", ()):
            jb = jumpers_by_id.get(jid)
            if jb:
                # Virtual link across jumper nodes
                n1, n2 = str(jb["node_1"]), str(jb["node_2"])
                for c1 in list(node_adj_c.get(n1, ())):
                    if c1 not in node_adj_c[n2]:
                        node_adj_c[n2].append(c1)
                for c2 in list(node_adj_c.get(n2, ())):
                    if c2 not in node_adj_c[n1]:
                        node_adj_c[n1].append(c2)

        core_keys = sorted(distinct_cores.keys())
        reported_pairs_net: set[tuple[str, str]] = set()
        for idx_k1 in range(len(core_keys)):
            for idx_k2 in range(idx_k1 + 1, len(core_keys)):
                k1, k2 = core_keys[idx_k1], core_keys[idx_k2]
                if (k1, k2) in reported_pairs_net:
                    continue
                reported_pairs_net.add((k1, k2))
                starts = set(distinct_cores[k1])
                targets = set(distinct_cores[k2])

                # Same single continuous conductor carries both distinct stream labels!
                same_cids = sorted(starts & targets)
                if same_cids:
                    c_same = conductors_by_id[same_cids[0]]
                    mid_c_xy = c_same.get("midpoint_xy") or net.get("midpoint_xy") or [0.0, 0.0]
                    jx, jy = float(mid_c_xy[0]), float(mid_c_xy[1])
                    h_same = str(c_same["handle"])
                    violations.append(
                        _make_violation(
                            code="UNINTENDED_CROSS_CONNECTION",
                            x=jx,
                            y=jy,
                            handle=h_same,
                            handles=[h_same],
                            net_id=str(net["id"]),
                            message=(
                                f"Distinct labelled streams ({k1!r} and {k2!r}) share continuous pipe {h_same!r} "
                                f"around ({jx:.2f}, {jy:.2f}) mm without an intervening valve or equipment."
                            ),
                        )
                    )
                    continue

                # Shortest path in conductor graph from `starts` to `targets`
                q_bfs: deque[tuple[str, list[tuple[str, str]]]] = deque((s_cid, []) for s_cid in starts)
                seen_c = set(starts)
                join_node_id: str | None = None
                join_handles: list[str] = []

                while q_bfs and join_node_id is None:
                    cur_cid, path_nodes = q_bfs.popleft()
                    cur_c = conductors_by_id[cur_cid]
                    for shared_nid in (str(cur_c["node_start"]), str(cur_c["node_end"])):
                        for nxt_cid in node_adj_c.get(shared_nid, ()):
                            new_path = [*path_nodes, (shared_nid, nxt_cid)]
                            if nxt_cid in targets:
                                # Prefer degree >= 3 T-junction along the path if present, else immediate shared node
                                t_nodes = [
                                    nid_p
                                    for nid_p, _ in new_path
                                    if int(nodes_by_id.get(nid_p, {}).get("degree", 0)) >= 3
                                ]
                                join_node_id = t_nodes[0] if t_nodes else new_path[-1][0]
                                h_a = str(conductors_by_id[starts.copy().pop()]["handle"])
                                h_b = str(conductors_by_id[nxt_cid]["handle"])
                                node_hs = list(nodes_by_id.get(join_node_id, {}).get("handles") or [])
                                join_handles = [*node_hs, h_a, h_b]
                                break
                            if nxt_cid not in seen_c:
                                seen_c.add(nxt_cid)
                                q_bfs.append((nxt_cid, new_path))
                        if join_node_id is not None:
                            break

                if join_node_id and join_node_id in nodes_by_id:
                    jn = nodes_by_id[join_node_id]
                    jx, jy = float(jn["x"]), float(jn["y"])
                    h_prim = join_handles[0] if join_handles else str(net["conductor_handles"][0])
                    violations.append(
                        _make_violation(
                            code="UNINTENDED_CROSS_CONNECTION",
                            x=jx,
                            y=jy,
                            handle=h_prim,
                            handles=join_handles,
                            net_id=str(net["id"]),
                            message=f"Distinct labelled streams ({k1!r} and {k2!r}) join directly at ({jx:.2f}, {jy:.2f}) mm without an intervening valve or equipment.",
                        )
                    )

    # -----------------------------------------------------------------------
    # 4. CHECK_VALVE_DIRECTION_CONFLICT
    # -----------------------------------------------------------------------
    # Build net-level & inline-valve graph to infer flow direction from:
    # (a) inline flow arrows, (b) equipment role topology, (c) opposing check valves in series.
    inline_port_links: dict[str, list[tuple[str, str, tuple[float, float], str, str, tuple[float, float]]]] = {}
    # comp_id -> [(node0, net0, xy0, node1, net1, xy1)]
    net_inline_neighbors: dict[str, list[tuple[str, str, str, str]]] = defaultdict(list)
    # net_id -> [(other_net_id, comp_id, my_node_id, other_node_id)]

    for comp in components_list:
        if comp.get("kind") not in {"valve", "check_valve"}:
            continue
        ports = [
            p
            for p in comp.get("ports", ())
            if p.get("node_id") and p.get("net_id") and not nets_by_id.get(str(p["net_id"]), {}).get("is_instrument_signal")
        ]
        # Deduplicate by node_id
        uniq_ports: list[Mapping[str, Any]] = []
        for p in ports:
            if not any(u["node_id"] == p["node_id"] for u in uniq_ports):
                uniq_ports.append(p)
        if len(uniq_ports) == 2:
            p0, p1 = uniq_ports[0], uniq_ports[1]
            n0, net0 = str(p0["node_id"]), str(p0["net_id"])
            n1, net1 = str(p1["node_id"]), str(p1["net_id"])
            xy0 = (float(p0["xy"][0]), float(p0["xy"][1]))
            xy1 = (float(p1["xy"][0]), float(p1["xy"][1]))
            inline_port_links[str(comp["id"])] = [(n0, net0, xy0, n1, net1, xy1)]
            if net0 != net1:
                net_inline_neighbors[net0].append((net1, str(comp["id"]), n0, n1))
                net_inline_neighbors[net1].append((net0, str(comp["id"]), n1, n0))

    branch_nodes = {
        nd_id
        for nd_id, nd in nodes_by_id.items()
        if len(nd.get("conductor_ids", ())) >= 3
        and sum(
            1
            for c_id in nd["conductor_ids"]
            if c_id in conductors_by_id and not conductors_by_id[c_id].get("is_instrument_signal")
        ) >= 3
    }
    has_any_flow_hints = bool(netlist.get("flow_arrows")) or any(
        c.get("flow_direction_hints") for c in conductors_list
    )

    def _infer_net_arrow_flow_toward_node(start_net_id: str, target_node_id: str) -> int:
        """Return `+1` if inline arrows on `start_net_id` (and unbranched inline chain) flow TOWARD `target_node_id`,
        `-1` if AWAY from `target_node_id`, or `0` if no arrow evidence."""
        if not has_any_flow_hints:
            return 0
        # Walk within start_net_id from each conductor with flow_direction_hints toward target_node_id
        votes: list[int] = []
        visited_nets = {start_net_id}
        queue_n: deque[tuple[str, str]] = deque([(start_net_id, target_node_id)])

        while queue_n:
            cur_nid, sink_node = queue_n.popleft()
            cur_net = nets_by_id.get(cur_nid)
            if not cur_net:
                continue
            cids = list(cur_net.get("conductor_ids") or ())
            # BFS distances (in conductor hops) from sink_node inside cur_net
            node_dist: dict[str, int] = {sink_node: 0}
            dq = deque([sink_node])
            adj_n: dict[str, list[str]] = defaultdict(list)
            for cid in cids:
                co = conductors_by_id[cid]
                u, v = str(co["node_start"]), str(co["node_end"])
                adj_n[u].append(v)
                adj_n[v].append(u)
            for jid in cur_net.get("jumper_ids", ()):
                jb = jumpers_by_id.get(jid)
                if jb:
                    u, v = str(jb["node_1"]), str(jb["node_2"])
                    adj_n[u].append(v)
                    adj_n[v].append(u)
            while dq:
                un = dq.popleft()
                for vn in adj_n.get(un, ()):
                    if vn not in node_dist:
                        node_dist[vn] = node_dist[un] + 1
                        dq.append(vn)

            for cid in cids:
                co = conductors_by_id[cid]
                hints = co.get("flow_direction_hints") or ()
                if not hints:
                    continue
                u, v = str(co["node_start"]), str(co["node_end"])
                du, dv = node_dist.get(u), node_dist.get(v)
                if du is None or dv is None or du == dv:
                    # Single-conductor net where only one end is sink_node
                    if u == sink_node and v != sink_node:
                        du, dv = 0, 1
                    elif v == sink_node and u != sink_node:
                        du, dv = 1, 0
                    else:
                        continue
                for h in hints:
                    fwd = bool(h.get("forward_start_to_end"))
                    # fwd=True means flow is u -> v. If dv < du, v is closer to sink_node -> flow TOWARD sink_node (+1)
                    if fwd:
                        votes.append(1 if dv < du else -1)
                    else:
                        votes.append(1 if du < dv else -1)

            # Propagate across unbranched 2-port inline valves if cur_net has no process branches (<= 2 terminal connections)
            proc_comps = [
                components_by_id[cid_a]
                for cid_a in cur_net.get("attached_component_ids", ())
                if cid_a in components_by_id and components_by_id[cid_a].get("kind") != "instrument"
            ]
            has_t_branch = not branch_nodes.isdisjoint(cur_net.get("node_ids", ()))
            if not has_t_branch and len(proc_comps) <= 2:
                for nxt_net, _vcid, my_nd, other_nd in net_inline_neighbors.get(cur_nid, ()):
                    if my_nd != sink_node and nxt_net not in visited_nets:
                        visited_nets.add(nxt_net)
                        queue_n.append((nxt_net, other_nd))

        if votes and all(v > 0 for v in votes):
            return 1
        if votes and all(v < 0 for v in votes):
            return -1
        return 0

    # A serial run of valves visits the same terminals from either side.
    # Only their intrinsic rank is reusable: each search must still honour
    # its own blocked valve, visited nets and attachment order.
    equipment_ranks: dict[str, float | None] = {}

    def _reachable_equipment_info(start_net_id: str, blocked_comp_id: str) -> tuple[list[float], list[Mapping[str, Any]]]:
        """Collect `(hydraulic_ranks, equipment_comps)` reachable from `start_net_id` without crossing `blocked_comp_id`."""
        ranks: list[float] = []
        eq_comps: list[Mapping[str, Any]] = []
        visited_n = {start_net_id}
        q_n = deque([start_net_id])
        while q_n:
            cnid = q_n.popleft()
            cnet = nets_by_id.get(cnid)
            if not cnet:
                continue
            for comp_id in cnet.get("attached_component_ids", ()):
                if comp_id == blocked_comp_id or comp_id not in components_by_id:
                    continue
                comp_o = components_by_id[comp_id]
                if comp_id not in equipment_ranks:
                    equipment_ranks[comp_id] = _equipment_hydraulic_rank(comp_o)
                rk = equipment_ranks[comp_id]
                if rk is not None:
                    ranks.append(rk)
                    eq_comps.append(comp_o)
            for nxt_nid, via_comp, _, _ in net_inline_neighbors.get(cnid, ()):
                if via_comp == blocked_comp_id or nxt_nid in visited_n:
                    continue
                visited_n.add(nxt_nid)
                q_n.append(nxt_nid)
        return (ranks, eq_comps)

    def _is_suction_capable_tank(c_eq: Mapping[str, Any]) -> bool:
        if str(c_eq.get("kind", "")) != "equipment":
            return False
        att = c_eq.get("attribs") or {}
        role_att = str(att.get("ROLE", "") or att.get("DIR", "")).upper()
        if role_att in {"SINK", "OUT", "OUTLET", "PRODUCT", "DISCHARGE_SINK", "DRAIN", "VENT"}:
            return False
        sub_l = str(c_eq.get("subkind") or "").lower()
        tag_u = str(c_eq.get("tag") or "").upper()
        return ((sub_l == "tank" or tag_u.startswith(("TK-", "TK_", "T-", "T_")))
                and not _SUCTION_EXCLUSION.search(tag_u))

    def _is_pump_or_compressor(c_eq: Mapping[str, Any]) -> bool:
        if str(c_eq.get("kind", "")) != "equipment":
            return False
        sub_l = str(c_eq.get("subkind") or "").lower()
        tag_u = str(c_eq.get("tag") or "").upper()
        return sub_l in {"pump", "compressor", "blower"} or tag_u.startswith(("P-", "P_", "PM-", "PU-"))

    flagged_check_valves: set[str] = set()

    for comp in netlist.get("components", ()):
        if comp.get("kind") != "check_valve":
            continue
        cid_cv = str(comp["id"])
        fuv_raw = comp.get("flow_dir_uv")
        if not fuv_raw or len(fuv_raw) < 2:
            continue
        cv_uv = (float(fuv_raw[0]), float(fuv_raw[1]))
        links = inline_port_links.get(cid_cv)
        if not links:
            continue
        n0, net0, xy0, n1, net1, xy1 = links[0]

        # Local forward unit vector from port 0 to port 1 across the check valve
        u_01 = _normalize_uv(xy1[0] - xy0[0], xy1[1] - xy0[1])
        if u_01 is None:
            # Fallback to incident conductor tangents
            c0 = next((conductors_by_id[c] for c in nodes_by_id[n0].get("conductor_ids", ()) if c in conductors_by_id), None)
            if c0:
                s0, e0 = c0["start_xy"], c0["end_xy"]
                u_01 = _normalize_uv(e0[0] - s0[0], e0[1] - s0[1]) if c0["node_end"] == n0 else _normalize_uv(s0[0] - e0[0], s0[1] - e0[1])
        if u_01 is None:
            continue

        # Infer actual flow sign (+1 means n0 -> n1, -1 means n1 -> n0)
        flow_sign = 0
        reason_str = ""

        # (a) Inline flow arrows
        arr_from_0 = _infer_net_arrow_flow_toward_node(net0, n0)  # +1 if net0 flows into n0 (so n0->n1)
        arr_from_1 = _infer_net_arrow_flow_toward_node(net1, n1)  # -1 if net1 flows away from n1 (so n0->n1)
        arr_votes: list[int] = []
        if arr_from_0 != 0:
            arr_votes.append(arr_from_0)
        if arr_from_1 != 0:
            arr_votes.append(-arr_from_1)
        if arr_votes and all(v > 0 for v in arr_votes):
            flow_sign = 1
            reason_str = "inline flow arrow"
        elif arr_votes and all(v < 0 for v in arr_votes):
            flow_sign = -1
            reason_str = "inline flow arrow"

        # (b) Equipment role topology (respecting valid pump-suction `Tank -> CV -> Pump` lines when no arrow contradicts!)
        if flow_sign == 0 and net0 != net1:
            r0, eq0 = _reachable_equipment_info(net0, cid_cv)
            r1, eq1 = _reachable_equipment_info(net1, cid_cv)
            if r0 and r1:
                suction_0_to_1 = bool(eq0 and eq1 and all(_is_suction_capable_tank(c) for c in eq0) and any(_is_pump_or_compressor(c) for c in eq1))
                suction_1_to_0 = bool(eq0 and eq1 and all(_is_suction_capable_tank(c) for c in eq1) and any(_is_pump_or_compressor(c) for c in eq0))
                if not (suction_0_to_1 or suction_1_to_0):
                    max0, min0 = max(r0), min(r0)
                    max1, min1 = max(r1), min(r1)
                    if (max0 > max1 and min0 >= min1) or (min0 > min1 and max0 >= max1):
                        flow_sign = 1
                        reason_str = "equipment source-to-sink topology"
                    elif (max1 > max0 and min1 >= min0) or (min1 > min0 and max1 >= max0):
                        flow_sign = -1
                        reason_str = "equipment source-to-sink topology"

        if flow_sign != 0:
            actual_uv = (u_01[0] * flow_sign, u_01[1] * flow_sign)
            dot_val = cv_uv[0] * actual_uv[0] + cv_uv[1] * actual_uv[1]
            if dot_val < -0.25:
                flagged_check_valves.add(cid_cv)
                inc_handles = [str(comp["handle"])]
                for nid_inc in (n0, n1):
                    for h_inc in nodes_by_id[nid_inc].get("handles", ()):
                        if h_inc not in inc_handles:
                            inc_handles.append(h_inc)
                cx, cy = float(comp["center_xy"][0]), float(comp["center_xy"][1])
                violations.append(
                    _make_violation(
                        code="CHECK_VALVE_DIRECTION_CONFLICT",
                        x=cx,
                        y=cy,
                        handle=str(comp["handle"]),
                        handles=inc_handles,
                        net_id=net0,
                        message=(
                            f"Check valve {comp.get('tag')!r} at ({cx:.2f}, {cy:.2f}) mm opposes process flow "
                            f"inferred from {reason_str} (dot={dot_val:.2f})."
                        ),
                    )
                )

    # (c) Check for opposing check valves in series on the same unbranched path (even when symmetric vessels lack arrows)
    visited_series_cvs: set[str] = set()
    for comp in netlist.get("components", ()):
        if comp.get("kind") != "check_valve":
            continue
        cid0 = str(comp["id"])
        if cid0 in visited_series_cvs or cid0 not in inline_port_links:
            continue
        # Walk maximal unbranched inline chain in both directions from cid0
        n0, net0, xy0, n1, net1, xy1 = inline_port_links[cid0][0]
        chain_cvs: list[tuple[str, int]] = []  # (cv_comp_id, +1 if aligned with chain direction else -1)

        def _cv_sign_from_to(cv_id: str, in_node: str) -> int:
            ln0, _, lxy0, ln1, _, lxy1 = inline_port_links[cv_id][0]
            fwd_vec = _normalize_uv(lxy1[0] - lxy0[0], lxy1[1] - lxy0[1]) if in_node == ln0 else _normalize_uv(lxy0[0] - lxy1[0], lxy0[1] - lxy1[1])
            fuv = components_by_id[cv_id].get("flow_dir_uv")
            if fwd_vec is None or not fuv:
                return 0
            d = float(fuv[0]) * fwd_vec[0] + float(fuv[1]) * fwd_vec[1]
            return 1 if d >= 0.25 else (-1 if d <= -0.25 else 0)

        s0_sign = _cv_sign_from_to(cid0, n0)
        if s0_sign == 0:
            continue
        chain_cvs.append((cid0, s0_sign))
        visited_series_cvs.add(cid0)

        # Walk forward from (net1, entered at n1)
        cur_net_f, enter_nd_f = net1, n1
        seen_chain_nets = {net0, net1}
        while True:
            cnet_o = nets_by_id.get(cur_net_f)
            if not cnet_o:
                break
            has_branch = not branch_nodes.isdisjoint(cnet_o.get("node_ids", ()))
            non_inst_comps = [
                c_a
                for c_a in cnet_o.get("attached_component_ids", ())
                if c_a in components_by_id and components_by_id[c_a].get("kind") != "instrument"
            ]
            if has_branch or len(non_inst_comps) != 2:
                break
            nxt_steps = [
                item for item in net_inline_neighbors.get(cur_net_f, ()) if item[2] != enter_nd_f and item[0] not in seen_chain_nets
            ]
            if len(nxt_steps) != 1:
                break
            nxt_net_id, nxt_comp_id, my_exit_nd, nxt_enter_nd = nxt_steps[0]
            seen_chain_nets.add(nxt_net_id)
            if components_by_id[nxt_comp_id].get("kind") == "check_valve" and nxt_comp_id in inline_port_links:
                visited_series_cvs.add(nxt_comp_id)
                sgn = _cv_sign_from_to(nxt_comp_id, my_exit_nd)
                if sgn != 0:
                    chain_cvs.append((nxt_comp_id, sgn))
            cur_net_f, enter_nd_f = nxt_net_id, nxt_enter_nd

        # Walk backward from (net0, exited at n0)
        cur_net_b, exit_nd_b = net0, n0
        while True:
            cnet_o = nets_by_id.get(cur_net_b)
            if not cnet_o:
                break
            has_branch = not branch_nodes.isdisjoint(cnet_o.get("node_ids", ()))
            non_inst_comps = [
                c_a
                for c_a in cnet_o.get("attached_component_ids", ())
                if c_a in components_by_id and components_by_id[c_a].get("kind") != "instrument"
            ]
            if has_branch or len(non_inst_comps) != 2:
                break
            prev_steps = [
                item for item in net_inline_neighbors.get(cur_net_b, ()) if item[2] != exit_nd_b and item[0] not in seen_chain_nets
            ]
            if len(prev_steps) != 1:
                break
            prv_net_id, prv_comp_id, my_enter_nd, prv_exit_nd = prev_steps[0]
            seen_chain_nets.add(prv_net_id)
            if components_by_id[prv_comp_id].get("kind") == "check_valve" and prv_comp_id in inline_port_links:
                visited_series_cvs.add(prv_comp_id)
                sgn = _cv_sign_from_to(prv_comp_id, prv_exit_nd)
                if sgn != 0:
                    chain_cvs.insert(0, (prv_comp_id, sgn))
            cur_net_b, exit_nd_b = prv_net_id, prv_exit_nd

        pos_cvs = [cv_id for cv_id, sgn in chain_cvs if sgn > 0]
        neg_cvs = [cv_id for cv_id, sgn in chain_cvs if sgn < 0]
        if pos_cvs and neg_cvs and not (set(pos_cvs + neg_cvs) & flagged_check_valves):
            # Flag minority-direction check valves (or the opposing downstream check valve on 1-vs-1 tie)
            conflict_ids = neg_cvs if len(pos_cvs) >= len(neg_cvs) else pos_cvs
            for bad_id in conflict_ids:
                flagged_check_valves.add(bad_id)
                bad_comp = components_by_id[bad_id]
                bn0, bnet0, _, bn1, _, _ = inline_port_links[bad_id][0]
                inc_h = [str(bad_comp["handle"])]
                for cv_other, _ in chain_cvs:
                    oh = str(components_by_id[cv_other]["handle"])
                    if oh not in inc_h:
                        inc_h.append(oh)
                for nid_inc in (bn0, bn1):
                    for h_inc in nodes_by_id[nid_inc].get("handles", ()):
                        if h_inc not in inc_h:
                            inc_h.append(h_inc)
                bcx, bcy = float(bad_comp["center_xy"][0]), float(bad_comp["center_xy"][1])
                violations.append(
                    _make_violation(
                        code="CHECK_VALVE_DIRECTION_CONFLICT",
                        x=bcx,
                        y=bcy,
                        handle=str(bad_comp["handle"]),
                        handles=inc_h,
                        net_id=bnet0,
                        message=(
                            f"Check valve {bad_comp.get('tag')!r} at ({bcx:.2f}, {bcy:.2f}) mm opposes another "
                            f"check valve in series on the same unbranched pipe run."
                        ),
                    )
                )

    counts_by_code = {
        "DANGLING_NET_END": 0,
        "UNLABELLED_STREAM": 0,
        "CHECK_VALVE_DIRECTION_CONFLICT": 0,
        "UNINTENDED_CROSS_CONNECTION": 0,
    }
    for v in violations:
        counts_by_code[v["code"]] = counts_by_code.get(v["code"], 0) + 1

    conductor_count = int(netlist.get("conductor_count", 0))
    component_count = int(netlist.get("component_count", 0))
    node_count = int(netlist.get("node_count", 0))
    net_count = int(netlist.get("net_count", 0))
    jumper_bridge_count = int(netlist.get("jumper_bridge_count", 0))
    netlist_summary = {
        "conductor_count": conductor_count,
        "component_count": component_count,
        "node_count": node_count,
        "net_count": net_count,
        "jumper_bridge_count": jumper_bridge_count,
    }
    recognized_counts = {
        "equipment_and_component_count": component_count,
        "pipe_line_count": conductor_count,
        "network_count": net_count,
        "node_count": node_count,
        "jumper_bridge_count": jumper_bridge_count,
    }
    has_verifiable_network = conductor_count > 0 and net_count > 0
    if not has_verifiable_network:
        status = "unverified"
        passed = False
        unverified_reason = (
            "zero_pipe_lines_and_zero_networks"
            if (conductor_count == 0 and net_count == 0)
            else ("zero_pipe_lines" if conductor_count == 0 else "zero_verifiable_networks")
        )
    else:
        passed = len(violations) == 0
        status = "passed" if passed else "failed"
        unverified_reason = None

    return {
        "schema": PID_VERIFICATION_SCHEMA,
        "schema_version": PID_VERIFICATION_SCHEMA,
        "status": status,
        "verified": has_verifiable_network,
        "passed": passed,
        "ok": passed,
        **({"unverified_reason": unverified_reason} if unverified_reason is not None else {}),
        "snap_tol_mm": snap_tol,
        "violation_count": len(violations),
        "error_count": len(violations),
        "counts_by_code": counts_by_code,
        "violations": violations,
        "issues": list(violations),
        "defects": list(violations),
        "recognized_counts": recognized_counts,
        "netlist_summary": netlist_summary,
    }


__all__ = [
    "PID_NETLIST_SCHEMA",
    "PID_VERIFICATION_SCHEMA",
    "UniformSpatialGrid2D",
    "extract_pid_netlist",
    "verify_pid_netlist",
]
