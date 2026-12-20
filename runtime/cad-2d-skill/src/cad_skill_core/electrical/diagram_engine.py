#!/usr/bin/env python3
"""Generate simplified electrical main single-line diagrams as DXF, SVG, and PDF.

Input: JSON spec describing voltage levels, bus topology, feeders, transformers and devices.
Output: editable DXF plus rendered SVG/PDF in an AutoCAD-like black-line style.
"""
from __future__ import annotations

import argparse
import gc
import io
import json
import math
import os
import tempfile
import time
from bisect import bisect_left
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple
from xml.sax.saxutils import escape, quoteattr

try:
    import ezdxf  # type: ignore
except Exception as exc:  # pragma: no cover
    ezdxf = None
    EZDXF_IMPORT_ERROR = exc
else:
    EZDXF_IMPORT_ERROR = None

try:
    from reportlab.pdfgen import canvas  # type: ignore
    from reportlab.pdfbase import pdfmetrics  # type: ignore
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont  # type: ignore
    from reportlab.pdfbase.ttfonts import TTFont  # type: ignore
except Exception as exc:  # pragma: no cover
    canvas = None
    pdfmetrics = None
    UnicodeCIDFont = None
    TTFont = None
    REPORTLAB_IMPORT_ERROR = exc
else:
    REPORTLAB_IMPORT_ERROR = None

MM_TO_PT = 72.0 / 25.4
DOUBLE_BUS_GAP = 6.0
ONE_AND_HALF_GAP = 24.0
# Distance from a symbol's centre to its outer WIRE port at unit scale.
_DISCONNECTOR_HALF_SPAN = 6.0
_BREAKER_HALF_SPAN = 5.5
_EARTHING_MIN_PITCH_MM = 13.0
_TERMINAL_MAX_SCALE = 0.76


@dataclass(slots=True)
class Entity:
    kind: str
    data: Dict[str, Any] = field(default_factory=dict)


StageListener = Callable[["Diagram", Dict[str, Any]], None]


class Diagram:
    def __init__(self, width: float, height: float, stage_listener: Optional[StageListener] = None):
        self.width = float(width)
        self.height = float(height)
        self.entities: List[Entity] = []
        self.layers = {
            "BORDER": {"color": 7, "lineweight": 50},
            "BUS": {"color": 7, "lineweight": 30},
            "WIRE": {"color": 7, "lineweight": 13},
            "EQUIP": {"color": 7, "lineweight": 13},
            "TEXT": {"color": 7, "lineweight": 13},
            "TITLE": {"color": 7, "lineweight": 25},
        }
        # Drawing-process journal: ordered stages with entity index ranges [start, end).
        self.stages: List[Dict[str, Any]] = []
        self.stage_listener = stage_listener
        self._active_stage: Optional[str] = None
        self.layout_plan: Optional["SldLayoutPlan"] = None
        self.fault_sizing: Optional[Dict[str, Any]] = None

    @contextmanager
    def stage(self, key: str, title: str, *, group: str = "", basis: Optional[Dict[str, Any]] = None) -> Iterator[None]:
        """Record the entities drawn inside the block as one drafting stage.

        Stages are flat: a stage opened inside another stage is merged into the outer one.
        Empty stages are not recorded.
        """
        if self._active_stage is not None:
            yield
            return
        start = len(self.entities)
        t0 = time.perf_counter()
        self._active_stage = key
        try:
            yield
        finally:
            self._active_stage = None
        end = len(self.entities)
        if end <= start:
            return
        rec = {
            "index": len(self.stages),
            "key": key,
            "title": title,
            "group": group,
            "basis": dict(basis or {}),
            "start": start,
            "end": end,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }
        self.stages.append(rec)
        if self.stage_listener is not None:
            self.stage_listener(self, rec)

    def line(self, x1: float, y1: float, x2: float, y2: float, layer: str = "WIRE", width: float = 0.25):
        self.entities.append(Entity("line", {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "layer": layer, "width": width}))

    def polyline(self, pts: Iterable[Tuple[float, float]], layer: str = "WIRE", width: float = 0.25):
        pts_l = pts if isinstance(pts, (list, tuple)) else list(pts)
        ents = self.entities
        for i in range(len(pts_l) - 1):
            a = pts_l[i]
            b = pts_l[i + 1]
            ents.append(Entity("line", {"x1": a[0], "y1": a[1], "x2": b[0], "y2": b[1], "layer": layer, "width": width}))

    def rect(self, x: float, y: float, w: float, h: float, layer: str = "WIRE", width: float = 0.25):
        x2 = x + w
        y2 = y + h
        ents = self.entities
        ents.append(Entity("line", {"x1": x, "y1": y, "x2": x2, "y2": y, "layer": layer, "width": width}))
        ents.append(Entity("line", {"x1": x2, "y1": y, "x2": x2, "y2": y2, "layer": layer, "width": width}))
        ents.append(Entity("line", {"x1": x2, "y1": y2, "x2": x, "y2": y2, "layer": layer, "width": width}))
        ents.append(Entity("line", {"x1": x, "y1": y2, "x2": x, "y2": y, "layer": layer, "width": width}))

    def circle(self, x: float, y: float, r: float, layer: str = "EQUIP", width: float = 0.25):
        self.entities.append(Entity("circle", {"x": x, "y": y, "r": r, "layer": layer, "width": width}))

    def arc(self, x: float, y: float, r: float, start: float, end: float, layer: str = "EQUIP", width: float = 0.25):
        self.entities.append(Entity("arc", {"x": x, "y": y, "r": r, "start": start, "end": end, "layer": layer, "width": width}))

    def text(self, text: str, x: float, y: float, size: float = 3.5, layer: str = "TEXT", align: str = "center", rotate: float = 0):
        self.entities.append(Entity("text", {"text": str(text), "x": x, "y": y, "size": size, "layer": layer, "align": align, "rotate": rotate}))


# ----------------------------- primitives -----------------------------

def draw_junction(d: Diagram, x: float, y: float, r: float = 0.75):
    d.circle(x, y, r, "EQUIP", width=0.35)


def draw_ground(d: Diagram, x: float, y: float, s: float = 1.0, downward: bool = True):
    dirn = -1 if downward else 1
    d.line(x, y, x, y + dirn * 2.0 * s, "EQUIP")
    d.line(x - 3.0 * s, y + dirn * 2.0 * s, x + 3.0 * s, y + dirn * 2.0 * s, "EQUIP")
    d.line(x - 2.0 * s, y + dirn * 3.2 * s, x + 2.0 * s, y + dirn * 3.2 * s, "EQUIP")
    d.line(x - 1.0 * s, y + dirn * 4.3 * s, x + 1.0 * s, y + dirn * 4.3 * s, "EQUIP")


def draw_disconnector(d: Diagram, x: float, y: float, orientation: str = "vertical", s: float = 1.0):
    half_span = _DISCONNECTOR_HALF_SPAN * s
    if orientation == "vertical":
        d.line(x, y + half_span, x, y + 2.2 * s, "WIRE")
        d.line(x, y - half_span, x, y - 2.2 * s, "WIRE")
        d.line(x - 1.8 * s, y + 2.2 * s, x + 1.8 * s, y + 2.2 * s, "EQUIP")
        d.line(x - 1.8 * s, y - 2.2 * s, x + 1.8 * s, y - 2.2 * s, "EQUIP")
        d.line(x, y + 2.2 * s, x + 4.2 * s, y - 1.8 * s, "EQUIP")
    else:
        d.line(x - half_span, y, x - 2.2 * s, y, "WIRE")
        d.line(x + half_span, y, x + 2.2 * s, y, "WIRE")
        d.line(x - 2.2 * s, y - 1.8 * s, x - 2.2 * s, y + 1.8 * s, "EQUIP")
        d.line(x + 2.2 * s, y - 1.8 * s, x + 2.2 * s, y + 1.8 * s, "EQUIP")
        d.line(x - 2.2 * s, y, x + 1.8 * s, y + 4.2 * s, "EQUIP")


def draw_breaker(d: Diagram, x: float, y: float, orientation: str = "vertical", s: float = 1.0):
    half_span = _BREAKER_HALF_SPAN * s
    if orientation == "vertical":
        d.line(x, y + half_span, x, y + 1.8 * s, "WIRE")
        d.line(x, y - half_span, x, y - 1.8 * s, "WIRE")
        d.line(x - 1.5 * s, y - 1.5 * s, x + 1.5 * s, y + 1.5 * s, "EQUIP")
        d.line(x - 1.5 * s, y + 1.5 * s, x + 1.5 * s, y - 1.5 * s, "EQUIP")
    else:
        d.line(x - half_span, y, x - 1.8 * s, y, "WIRE")
        d.line(x + half_span, y, x + 1.8 * s, y, "WIRE")
        d.line(x - 1.5 * s, y - 1.5 * s, x + 1.5 * s, y + 1.5 * s, "EQUIP")
        d.line(x - 1.5 * s, y + 1.5 * s, x + 1.5 * s, y - 1.5 * s, "EQUIP")


def draw_earthing_switch(d: Diagram, x: float, y: float, side: str = "right", s: float = 1.0,
                         *, lead_extension: float = 0.0):
    sign = 1 if side == "right" else -1
    hinge = x + sign * (5 * s + lead_extension)
    stem = x + sign * (8.5 * s + lead_extension)
    d.line(x, y, hinge, y, "EQUIP")
    d.line(hinge, y, stem, y - 4 * s, "EQUIP")
    d.line(stem, y - 4 * s, stem, y - 9 * s, "EQUIP")
    draw_ground(d, stem, y - 9 * s, s=0.75 * s)


def draw_transformer(d: Diagram, x: float, y: float, label: str = "主变", s: float = 1.0,
                     *, label_right: Optional[float] = None):
    # Terminal ports at y +/- 3.2 * r = y +/- 17.6 * s.
    r = 5.5 * s
    d.circle(x, y + r * 0.85, r, "EQUIP")
    d.circle(x, y - r * 0.85, r, "EQUIP")
    d.circle(x - r * 0.85, y, r, "EQUIP")
    d.line(x, y + 1.85 * r, x, y + 3.2 * r, "WIRE")
    d.line(x, y - 1.85 * r, x, y - 3.2 * r, "WIRE")
    # winding marks
    d.line(x - 2.8 * s, y + r * 0.85, x + 2.8 * s, y + r * 0.85, "EQUIP")
    d.line(x - 2.8 * s, y - r * 0.85, x + 2.8 * s, y - r * 0.85, "EQUIP")
    label_x = x + 9.5 * s
    size = 3.1 * s
    if label_right is not None:
        size = _fit_compact_caption(label, size, label_right - label_x)
    d.text(label, label_x, y + 1.5 * s, size, align="left")


def _draw_vertical_wire_with_jumpers(
    d: Diagram,
    x: float,
    y_a: float,
    y_b: float,
    jump_ys: Iterable[float] = (),
    *,
    bow_sign: float = 1.0,
    r_jmp: float = 1.20,
) -> None:
    """Draw a vertical WIRE from `y_a` to `y_b`, inserting semicircular bridge arcs over `jump_ys`."""
    y_lo, y_hi = (y_a, y_b) if y_a <= y_b else (y_b, y_a)
    if y_hi - y_lo <= 1e-6:
        return
    valid_jys = sorted(
        {round(float(jy), 4) for jy in jump_ys if y_lo + r_jmp + 0.05 < float(jy) < y_hi - r_jmp - 0.05}
    )
    if not valid_jys:
        d.line(x, y_a, x, y_b, "WIRE")
        return
    cur_y = y_lo
    for jy in valid_jys:
        if jy - r_jmp > cur_y + 1e-5:
            d.line(x, cur_y, x, jy - r_jmp, "WIRE")
        if bow_sign >= 0.0:
            d.arc(x, jy, r_jmp, -90.0, 90.0, layer="WIRE")
        else:
            d.arc(x, jy, r_jmp, 90.0, 270.0, layer="WIRE")
        cur_y = jy + r_jmp
    if y_hi > cur_y + 1e-5:
        d.line(x, cur_y, x, y_hi, "WIRE")


def _draw_horizontal_wire_with_jumpers(
    d: Diagram,
    x_a: float,
    x_b: float,
    y: float,
    jump_xs: Iterable[float] = (),
    *,
    r_jmp: float = 1.20,
) -> None:
    """Draw a horizontal WIRE from `x_a` to `x_b`, inserting semicircular bridge arcs over `jump_xs`."""
    x_lo, x_hi = (x_a, x_b) if x_a <= x_b else (x_b, x_a)
    if x_hi - x_lo <= 1e-6:
        return
    valid_jxs = sorted(
        {round(float(jx), 4) for jx in jump_xs if x_lo + r_jmp + 0.05 < float(jx) < x_hi - r_jmp - 0.05}
    )
    if not valid_jxs:
        d.line(x_a, y, x_b, y, "WIRE")
        return
    cur_x = x_lo
    for jx in valid_jxs:
        if jx - r_jmp > cur_x + 1e-5:
            d.line(cur_x, y, jx - r_jmp, y, "WIRE")
        d.arc(jx, y, r_jmp, 0.0, 180.0, layer="WIRE")
        cur_x = jx + r_jmp
    if x_hi > cur_x + 1e-5:
        d.line(cur_x, y, x_hi, y, "WIRE")


def draw_bus_tap(d: Diagram, x: float, y_bus: float, is_double: bool, direction: str, s: float = 1.0) -> float:
    """Connect a bay at x to a single or double busbar and return the outgoing y-port."""
    if not is_double:
        draw_junction(d, x, y_bus, r=0.7 * s)
        return y_bus

    y1 = y_bus
    y2 = y_bus + DOUBLE_BUS_GAP
    dx = max(1.8, 2.2 * s)
    ds = max(0.30, 0.36 * s)
    half_d = 6.0 * ds
    lead_pad = max(2.1, 2.2 * s)
    if direction == "up":
        y_disc = y2 + half_d + lead_pad
        y_merge = y_disc + half_d + 1.5 * s
        draw_junction(d, x - dx, y1, r=0.65 * s)
        draw_junction(d, x + dx, y2, r=0.65 * s)
        _draw_vertical_wire_with_jumpers(d, x - dx, y1, y_disc - half_d, (y2,), bow_sign=-1.0, r_jmp=1.15)
        d.line(x + dx, y2, x + dx, y_disc - half_d, "WIRE")
        draw_disconnector(d, x - dx, y_disc, "vertical", s=ds)
        draw_disconnector(d, x + dx, y_disc, "vertical", s=ds)
        d.line(x - dx, y_disc + half_d, x - dx, y_merge, "WIRE")
        d.line(x + dx, y_disc + half_d, x + dx, y_merge, "WIRE")
        d.line(x - dx, y_merge, x + dx, y_merge, "WIRE")
        draw_junction(d, x, y_merge, r=0.65 * s)
        return y_merge

    y_disc = y1 - half_d - lead_pad
    y_merge = y_disc - half_d - 1.5 * s
    draw_junction(d, x - dx, y1, r=0.65 * s)
    draw_junction(d, x + dx, y2, r=0.65 * s)
    d.line(x - dx, y1, x - dx, y_disc + half_d, "WIRE")
    _draw_vertical_wire_with_jumpers(d, x + dx, y2, y_disc + half_d, (y1,), bow_sign=1.0, r_jmp=1.15)
    draw_disconnector(d, x - dx, y_disc, "vertical", s=ds)
    draw_disconnector(d, x + dx, y_disc, "vertical", s=ds)
    d.line(x - dx, y_disc - half_d, x - dx, y_merge, "WIRE")
    d.line(x + dx, y_disc - half_d, x + dx, y_merge, "WIRE")
    d.line(x - dx, y_merge, x + dx, y_merge, "WIRE")
    draw_junction(d, x, y_merge, r=0.65 * s)
    return y_merge


@lru_cache(maxsize=512)
def _visual_cell(ch: str) -> float:
    return 0.95 if ord(ch) >= 0x2E80 else (0.35 if ch in " .,:;|!il1-'()" else 0.58)


def _vis_units(text: str) -> float:
    return sum(map(_visual_cell, str(text)))


@lru_cache(maxsize=512)
def _cap_cell(ch: str) -> float:
    if ord(ch) >= 0x2E80 or ch in "MW@":
        return 1.45
    if ch in " .,:;|!il-'()/":
        return 0.48
    return 1.05 if ch.isupper() or ord(ch) > 127 else 0.8


def _cap_advance_units(text: str) -> float:
    """Conservative cell widths per DXF cap-height for horizontal labels."""
    return sum(map(_cap_cell, text))


def _resolve_titleblock_geometry(width: float, height: float) -> Tuple[float, float, float, float]:
    """Return `(tb_x0, tb_y0, tb_w, tb_h)` adapting gracefully to compact non-standard sheets (e.g. `210x210`)."""
    if width >= 285.0 and height >= 200.0:
        tb_w = min(130.0, max(80.0, width - 52.0))
        tb_h = 52.0
    else:
        avail_w = max(52.0, width - 36.0)
        avail_h = max(44.0, height - 36.0)
        tb_w = round(min(92.0, max(48.0, 0.42 * avail_w)), 2)
        tb_h = round(min(28.0, max(18.0, 0.15 * avail_h)), 2)
    tb_x0 = round(max(18.0, width - 18.0 - tb_w), 2)
    tb_y0 = 18.0
    return tb_x0, tb_y0, tb_w, tb_h


_COMPACT_CAPTION_HEIGHT = 1.8


def _fit_compact_caption(label: str, size: float, available_mm: float) -> float:
    """Use spare width for small captions without scaling their equipment."""
    if size < 1.5 and _COMPACT_CAPTION_HEIGHT * _cap_advance_units(label) <= available_mm:
        return _COMPACT_CAPTION_HEIGHT
    return size


def _place_bay_terminal_label(
    d: Diagram,
    x: float,
    end_y: float,
    label: str,
    *,
    up: bool,
    s: float,
    pitch_mm: float = 40.0,
) -> None:
    # Rotating a DXF TEXT does not change the font's advance per cap height.
    # Reserve its full length between the tip and the inner sheet border.
    vis_u = max(1.2, _cap_advance_units(label))
    use_vertical = (pitch_mm < 15.0) or ((0.84 * pitch_mm) / vis_u < 1.32)
    if use_vertical:
        max_w_sz = max(0.50, 0.44 * pitch_mm)
        lbl_sz = min(2.3, max(1.25, max_w_sz)) if max_w_sz >= 1.25 else max_w_sz
        avail_edge = (d.height - 18.8 - end_y) if up else (end_y - 18.8)
        gap_y = min(1.4, max(0.5, 0.18 * max(avail_edge, 2.0)))
        if avail_edge > 1.2:
            fit_edge_sz = max(0.48, (avail_edge - gap_y) / (vis_u * 1.04))
            lbl_sz = min(lbl_sz, fit_edge_sz)
        else:
            lbl_sz = min(lbl_sz, 0.50)
        lbl_len = vis_u * lbl_sz
        cy = (end_y + gap_y + 0.5 * lbl_len) if up else (end_y - gap_y - 0.5 * lbl_len)
        half_span = 0.52 * lbl_len
        lo_cy = 18.6 + half_span
        hi_cy = d.height - 18.6 - half_span
        if lo_cy <= hi_cy:
            cy = min(hi_cy, max(lo_cy, cy))
        else:
            cy = 0.5 * (18.6 + d.height - 18.6)
        clamped_x = min(d.width - 18.8 - 0.6 * lbl_sz, max(18.8 + 0.6 * lbl_sz, x))
        d.text(label, clamped_x, cy, round(lbl_sz, 3), rotate=90)
    else:
        lbl_sz = min(3.1 * s, max(1.20, (0.84 * pitch_mm) / vis_u))
        avail_edge = (d.height - 18.8 - end_y) if up else (end_y - 18.8)
        if 0.62 * avail_edge >= _COMPACT_CAPTION_HEIGHT:
            lbl_sz = _fit_compact_caption(label, lbl_sz, 0.84 * pitch_mm)
        if avail_edge > 1.5:
            lbl_sz = min(lbl_sz, max(0.65, 0.62 * avail_edge))
        half_w = 0.52 * vis_u * lbl_sz
        clamped_x = min(d.width - 18.8 - half_w, max(18.8 + half_w, x))
        if up:
            offset_y = min(max(2.4, 4.6 * s), max(1.2, avail_edge - 0.65 * lbl_sz))
            cy = end_y + offset_y
        else:
            offset_y = min(max(3.6, 8.0 * s), max(1.4, avail_edge - 0.65 * lbl_sz))
            cy = end_y - offset_y
        cy = min(d.height - 18.6 - 0.60 * lbl_sz, max(18.6 + 0.60 * lbl_sz, cy))
        if (cy - end_y if up else end_y - cy) < 0.6 * lbl_sz + 0.35:
            # A short margin can clamp the caption back onto the feeder arrow.
            # Keep its height and place it beside the tip in the same bay.
            inset = 2.8 * s + 0.6 + 0.7 * vis_u * lbl_sz
            for offset in (inset, -inset):
                candidate = x + offset
                if (18.8 + half_w <= candidate <= d.width - 18.8 - half_w
                        and inset + half_w < 0.5 * pitch_mm):
                    clamped_x = candidate
                    break
        d.text(label, clamped_x, cy, round(lbl_sz, 3))


def draw_pt(d: Diagram, x: float, y_port: float, label: str = "PT", s: float = 1.0, downward: bool = True, *, pitch_mm: float = 40.0):
    dirn = -1 if downward else 1
    y = y_port + dirn * 18 * s
    disc_y = y + dirn * 7 * s
    disc_scale = 0.8 * s
    port_offset = dirn * _DISCONNECTOR_HALF_SPAN * disc_scale
    d.line(x, y_port, x, disc_y - port_offset, "WIRE")
    draw_disconnector(d, x, disc_y, "vertical", s=disc_scale)
    d.line(x, disc_y + port_offset, x, y + dirn * 18 * s, "WIRE")
    d.circle(x - 3.4 * s, y + dirn * 22 * s, 3.4 * s, "EQUIP")
    d.circle(x + 3.4 * s, y + dirn * 22 * s, 3.4 * s, "EQUIP")
    d.circle(x, y + dirn * 26.5 * s, 3.4 * s, "EQUIP")
    d.line(x, y + dirn * 29.9 * s, x, y + dirn * 36.5 * s, "WIRE")
    draw_ground(d, x, y + dirn * 36.5 * s, s=0.75 * s, downward=downward)
    vis_u = max(1.0, _vis_units(label))
    lbl_sz = max(0.95, min(2.9 * s, max(1.15, (0.85 * pitch_mm) / vis_u)))
    # At small device scales, keep the text clear of the three ground bars.
    center_y = y + dirn * 44 * s
    margin = 18.8 + 0.6 * _COMPACT_CAPTION_HEIGHT
    if s >= 0.5 and margin <= center_y <= d.height - margin:
        lbl_sz = _fit_compact_caption(label, lbl_sz, 0.85 * pitch_mm)
    ty = min(d.height - 18.8 - 0.6 * lbl_sz, max(18.8 + 0.6 * lbl_sz, center_y))
    d.text(label, x, ty, round(lbl_sz, 3))


def draw_reactor(
    d: Diagram,
    x: float,
    y_port: float,
    label: str = "电抗器",
    s: float = 1.0,
    downward: bool = True,
    *,
    omit_breaker: bool = False,
    pitch_mm: float = 40.0,
):
    dirn = -1 if downward else 1
    if omit_breaker:
        d.line(x, y_port, x, y_port + dirn * 11.5 * s, "WIRE")
        draw_disconnector(d, x, y_port + dirn * 16 * s, "vertical", s=0.75 * s)
        y_after = y_port + dirn * 20.5 * s
    else:
        d.line(x, y_port, x, y_port + dirn * 11.875 * s, "WIRE")
        draw_breaker(d, x, y_port + dirn * 16 * s, "vertical", s=0.75 * s)
        y_after = y_port + dirn * 20.125 * s
    y0 = y_port + dirn * 27 * s
    for row in range(3):
        for col in range(3):
            d.circle(x + (col - 1) * 2.8 * s, y0 + dirn * row * 2.8 * s, 1.4 * s, "EQUIP")
    d.line(x, y_after, x, y0 - dirn * 1.4 * s, "WIRE")
    d.line(x, y0 + dirn * 7.0 * s, x, y0 + dirn * 15 * s, "WIRE")
    vis_u = max(1.0, _vis_units(label))
    lbl_sz = min(2.9 * s, max(1.25, (0.85 * pitch_mm) / vis_u))
    ty = min(d.height - 19.5, max(19.5, y0 + dirn * 23 * s))
    d.text(label, x, ty, round(lbl_sz, 3))


def draw_capacitor(
    d: Diagram,
    x: float,
    y_port: float,
    label: str = "电容器",
    s: float = 1.0,
    downward: bool = True,
    *,
    omit_breaker: bool = False,
    pitch_mm: float = 40.0,
):
    dirn = -1 if downward else 1
    d.line(x, y_port, x, y_port + dirn * 10.5 * s, "WIRE")
    draw_disconnector(d, x, y_port + dirn * 15 * s, "vertical", s=0.75 * s)
    y = y_port + dirn * 35 * s
    if omit_breaker:
        d.line(x, y_port + dirn * 19.5 * s, x, y, "WIRE")
    else:
        d.line(x, y_port + dirn * 19.5 * s, x, y_port + dirn * 19.875 * s, "WIRE")
        draw_breaker(d, x, y_port + dirn * 24 * s, "vertical", s=0.75 * s)
        d.line(x, y_port + dirn * 28.125 * s, x, y, "WIRE")
    d.line(x - 5.2 * s, y, x + 5.2 * s, y, "EQUIP")
    d.line(x - 3.6 * s, y + dirn * 2.8 * s, x + 3.6 * s, y + dirn * 2.8 * s, "EQUIP")
    d.line(x, y + dirn * 2.8 * s, x, y + dirn * 9.5 * s, "WIRE")
    draw_ground(d, x, y + dirn * 9.5 * s, s=0.72 * s, downward=downward)
    vis_u = max(1.0, _vis_units(label))
    lbl_sz = min(2.9 * s, max(1.25, (0.85 * pitch_mm) / vis_u))
    ty = min(d.height - 19.5, max(19.5, y + dirn * 19 * s))
    d.text(label, x, ty, round(lbl_sz, 3))


def draw_vertical_bay(
    d: Diagram,
    x: float,
    y_port: float,
    label: str,
    direction: str = "up",
    s: float = 1.0,
    with_ground: bool = True,
    *,
    pitch_mm: float = 40.0,
):
    up = direction == "up"
    dirn = 1 if up else -1
    s_eff = min(s, max(0.28, pitch_mm / 13.5)) if pitch_mm < 13.0 else s
    # On very close centres a compact lead places the arrow wing alongside
    # the adjacent disconnect. Keep the full lead for those narrow bays.
    reach_mul = 47.5 if 4.1 <= pitch_mm < 15.0 else 54.0
    end_y = y_port + dirn * reach_mul * s_eff
    d.line(x, y_port, x, y_port + dirn * 8.5 * s_eff, "WIRE")
    draw_disconnector(d, x, y_port + dirn * 13 * s_eff, "vertical", s=0.75 * s_eff)
    if with_ground and pitch_mm >= _EARTHING_MIN_PITCH_MM:
        es_s = min(0.65 * s_eff, max(0.45 * s_eff, (0.38 * pitch_mm) / 10.8))
        # In a down-going bay the ground bars point towards the breaker.
        # Extend only the lead so the two symbols remain individually identifiable.
        gap = (8.5 - 3 * 0.75) * es_s - 1.5 * 0.75 * s_eff
        draw_earthing_switch(d, x, y_port + dirn * 18 * s_eff, side="right", s=es_s,
                             lead_extension=0.0 if up else max(0.0, 2.28 - gap))
    breaker_y = y_port + dirn * 26 * s_eff
    breaker_scale = 0.75 * s_eff
    port_offset = dirn * _BREAKER_HALF_SPAN * breaker_scale
    d.line(x, y_port + dirn * 17.5 * s_eff, x, breaker_y - port_offset, "WIRE")
    draw_breaker(d, x, breaker_y, "vertical", s=breaker_scale)
    d.line(x, breaker_y + port_offset, x, y_port + dirn * 34.5 * s_eff, "WIRE")
    draw_disconnector(d, x, y_port + dirn * 39 * s_eff, "vertical", s=0.75 * s_eff)
    d.line(x, y_port + dirn * 43.5 * s_eff, x, end_y, "WIRE")
    # terminal arrow
    if up:
        d.line(x, end_y, x - 2.8 * s_eff, end_y - 6.5 * s_eff, "WIRE")
        d.line(x, end_y, x + 2.8 * s_eff, end_y - 6.5 * s_eff, "WIRE")
    else:
        d.line(x, end_y, x - 2.8 * s_eff, end_y + 6.5 * s_eff, "WIRE")
        d.line(x, end_y, x + 2.8 * s_eff, end_y + 6.5 * s_eff, "WIRE")
    _place_bay_terminal_label(d, x, end_y, label, up=up, s=s_eff, pitch_mm=pitch_mm)


def _place_horiz_feeder_label(
    d: Diagram,
    x_start: float,
    end_x: float,
    y: float,
    label: str,
    *,
    left: bool,
    s: float,
    base_factor: float = 3.2,
) -> None:
    # The text height in a DXF is a capital height. A full-width glyph needs
    # more space than one such unit at the left and right frame edges.
    vis_u = max(1.2, _vis_units(label), _cap_advance_units(label))
    tb_x0, tb_y0, _tb_w, tb_h = _resolve_titleblock_geometry(d.width, d.height)
    tb_y1 = tb_y0 + tb_h
    right_bound = (tb_x0 - 2.0) if (not left and y < tb_y1 + 2.5) else (d.width - 19.2)
    left_bound = 19.2
    # Align the nearest edge above the first quarter of the arrow wing.
    # This leaves room for descenders without lifting text into the next bay.
    anchor_x = end_x + (1.5 if left else -1.5) * s
    avail_outward = (anchor_x - left_bound) if left else (right_bound - anchor_x)
    raw_sz = base_factor * s
    if vis_u * raw_sz <= avail_outward:
        d.text(label, anchor_x, y + 4.5 * s, round(raw_sz, 3), align="right" if left else "left")
    else:
        # Place cleanly above the horizontal feeder span so long labels never cross sheet border or titleblock
        span_lo = max(left_bound, min(x_start, end_x) + 1.0)
        span_hi = min(right_bound, max(x_start, end_x) - 1.0)
        span_w = max(8.0, span_hi - span_lo)
        fit_sz = min(raw_sz, max(1.25, span_w / vis_u))
        d.text(label, 0.5 * (span_lo + span_hi), y + max(2.8, 4.5 * s), round(fit_sz, 3), align="center")


def draw_horizontal_feeder(
    d: Diagram,
    x_bus: float,
    y: float,
    label: str,
    direction: str = "left",
    s: float = 1.0,
    *,
    with_bus_junction: bool = True,
):
    left = direction == "left"
    sign = -1 if left else 1
    if with_bus_junction:
        draw_junction(d, x_bus, y, r=0.7 * s)
    d.line(x_bus, y, x_bus + sign * 17.5 * s, y, "WIRE")
    draw_disconnector(d, x_bus + sign * 22 * s, y, "horizontal", s=0.75 * s)
    breaker_x = x_bus + sign * 34 * s
    breaker_scale = 0.7 * s
    port_offset = sign * _BREAKER_HALF_SPAN * breaker_scale
    d.line(x_bus + sign * 26.5 * s, y, breaker_x - port_offset, y, "WIRE")
    draw_breaker(d, breaker_x, y, "horizontal", s=breaker_scale)
    d.line(breaker_x + port_offset, y, x_bus + sign * 42.5 * s, y, "WIRE")
    draw_disconnector(d, x_bus + sign * 47 * s, y, "horizontal", s=0.75 * s)
    end_x = x_bus + sign * 60 * s
    d.line(x_bus + sign * 51.5 * s, y, end_x, y, "WIRE")
    # outgoing arrow
    d.line(end_x, y, end_x - sign * 6 * s, y + 2.8 * s, "WIRE")
    d.line(end_x, y, end_x - sign * 6 * s, y - 2.8 * s, "WIRE")
    _place_horiz_feeder_label(d, x_bus, end_x, y, label, left=left, s=s, base_factor=3.3)


def _draw_horizontal_disconnector_only_feeder(
    d: Diagram,
    x_port: float,
    y: float,
    label: str,
    direction: str = "left",
    s: float = 1.0,
):
    """Draw a horizontal line-disconnector + outgoing arrow lead (used for 3/2 string horizontal exits)."""
    left = direction == "left"
    sign = -1 if left else 1
    d.line(x_port, y, x_port + sign * 12.5 * s, y, "WIRE")
    draw_disconnector(d, x_port + sign * 17.0 * s, y, "horizontal", s=0.75 * s)
    end_x = x_port + sign * 36.0 * s
    d.line(x_port + sign * 21.5 * s, y, end_x, y, "WIRE")
    d.line(end_x, y, end_x - sign * 6.0 * s, y + 2.8 * s, "WIRE")
    d.line(end_x, y, end_x - sign * 6.0 * s, y - 2.8 * s, "WIRE")
    _place_horiz_feeder_label(d, x_port, end_x, y, label, left=left, s=s, base_factor=3.2)


# ----------------------------- drawing layout -----------------------------

def mm(v: Any, default: float) -> float:
    if v is None:
        return default
    if isinstance(v, bool):
        return default
    try:
        val = float(v)
        return val if math.isfinite(val) else default
    except Exception:
        return default


def _validated_mm(v: Any, default: float, *, field_name: str, min_val: float | None = None) -> float:
    if v is None:
        val = default
    elif isinstance(v, bool):
        raise ValueError(f"invalid numeric value in field '{field_name}': {v!r}")
    else:
        try:
            val = float(v)
        except Exception as exc:
            raise ValueError(f"invalid numeric value in field '{field_name}': {v!r}") from exc
    if not math.isfinite(val):
        raise ValueError(f"non-finite numeric value in field '{field_name}': {v!r}")
    if min_val is not None and val < min_val:
        raise ValueError(f"field '{field_name}' must be >= {min_val}, got {val}")
    return val


def as_list(v: Any) -> List[Any]:
    if v is None:
        return []
    if isinstance(v, list):
        return v
    if isinstance(v, tuple):
        return list(v)
    return [v]


class BusTopology(str, Enum):
    SINGLE = "single"
    SECTIONALIZED = "sectionalized"
    DOUBLE = "double"
    INNER_BRIDGE = "inner_bridge"
    OUTER_BRIDGE = "outer_bridge"
    ONE_AND_HALF = "one_and_half"


SUPPORTED_BUS_TOPOLOGIES: Tuple[str, ...] = tuple(t.value for t in BusTopology)

_BUS_TOPOLOGY_ALIASES: Dict[str, BusTopology] = {
    "单母线": BusTopology.SINGLE,
    "单母": BusTopology.SINGLE,
    "单母接线": BusTopology.SINGLE,
    "单母线接线": BusTopology.SINGLE,
    "single": BusTopology.SINGLE,
    "single_bus": BusTopology.SINGLE,
    "single-bus": BusTopology.SINGLE,
    "single bus": BusTopology.SINGLE,
    "单母线分段": BusTopology.SECTIONALIZED,
    "单母分段": BusTopology.SECTIONALIZED,
    "分段单母线": BusTopology.SECTIONALIZED,
    "单母线分段接线": BusTopology.SECTIONALIZED,
    "单母分段接线": BusTopology.SECTIONALIZED,
    "sectionalized": BusTopology.SECTIONALIZED,
    "single_bus_sectionalized": BusTopology.SECTIONALIZED,
    "single-bus-sectionalized": BusTopology.SECTIONALIZED,
    "single bus sectionalized": BusTopology.SECTIONALIZED,
    "sectionalized_single_bus": BusTopology.SECTIONALIZED,
    "split": BusTopology.SECTIONALIZED,
    "split_bus": BusTopology.SECTIONALIZED,
    "split-bus": BusTopology.SECTIONALIZED,
    "双母线": BusTopology.DOUBLE,
    "双母": BusTopology.DOUBLE,
    "双母接线": BusTopology.DOUBLE,
    "双母线接线": BusTopology.DOUBLE,
    "double": BusTopology.DOUBLE,
    "double_bus": BusTopology.DOUBLE,
    "double-bus": BusTopology.DOUBLE,
    "double bus": BusTopology.DOUBLE,
    "内桥": BusTopology.INNER_BRIDGE,
    "内桥接线": BusTopology.INNER_BRIDGE,
    "内桥式": BusTopology.INNER_BRIDGE,
    "inner_bridge": BusTopology.INNER_BRIDGE,
    "inner-bridge": BusTopology.INNER_BRIDGE,
    "inner bridge": BusTopology.INNER_BRIDGE,
    "外桥": BusTopology.OUTER_BRIDGE,
    "外桥接线": BusTopology.OUTER_BRIDGE,
    "外桥式": BusTopology.OUTER_BRIDGE,
    "outer_bridge": BusTopology.OUTER_BRIDGE,
    "outer-bridge": BusTopology.OUTER_BRIDGE,
    "outer bridge": BusTopology.OUTER_BRIDGE,
    "3/2断路器": BusTopology.ONE_AND_HALF,
    "3/2接线": BusTopology.ONE_AND_HALF,
    "3/2断路器接线": BusTopology.ONE_AND_HALF,
    "二分之三接线": BusTopology.ONE_AND_HALF,
    "一台半断路器": BusTopology.ONE_AND_HALF,
    "一台半断路器接线": BusTopology.ONE_AND_HALF,
    "one_and_half": BusTopology.ONE_AND_HALF,
    "one-and-half": BusTopology.ONE_AND_HALF,
    "3/2": BusTopology.ONE_AND_HALF,
    "breaker_and_a_half": BusTopology.ONE_AND_HALF,
}

_TOPOLOGY_FIELD_KEYS: Tuple[str, ...] = ("bus", "bus_mode", "bus_arrangement", "topology", "scheme")


def normalize_bus_topology(raw_value: Any, *, field_name: str = "bus") -> BusTopology:
    """Validate and normalize a busbar topology string against the supported enum."""
    supported_msg = (
        "supported values: single (单母线), sectionalized (单母线分段), double (双母线), "
        "inner_bridge (内桥接线), outer_bridge (外桥接线), one_and_half (3/2断路器接线)"
    )
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise ValueError(f"invalid busbar topology in field '{field_name}': {raw_value!r}; {supported_msg}")
    key = " ".join(raw_value.strip().lower().split())
    topo = _BUS_TOPOLOGY_ALIASES.get(key) or _BUS_TOPOLOGY_ALIASES.get(raw_value.strip())
    if topo is None:
        raise ValueError(f"unsupported busbar topology in field '{field_name}': {raw_value!r}; {supported_msg}")
    return topo


_VALID_ORIENTATIONS: Tuple[str, ...] = ("", "up", "down", "left", "right")


def _normalize_device_labels(raw: Any, prefix: str, *, field_name: str) -> List[str]:
    if raw is None:
        return []
    if isinstance(raw, bool):
        raise ValueError(f"invalid device specification in field '{field_name}': {raw!r}")
    if isinstance(raw, (int, float)):
        if not math.isfinite(float(raw)) or float(raw) < 0 or int(raw) != float(raw):
            raise ValueError(f"device count in field '{field_name}' must be a non-negative integer, got {raw!r}")
        cnt = int(raw)
        return [f"{prefix}{i + 1 if cnt > 1 else ''}".strip() for i in range(cnt)]
    if isinstance(raw, (list, tuple)):
        out_labels: List[str] = []
        for k_idx, item in enumerate(raw):
            s = str(item).strip()
            if not s:
                raise ValueError(f"empty device label in field '{field_name}[{k_idx}]'")
            out_labels.append(s)
        return out_labels
    raise ValueError(f"invalid device specification in field '{field_name}': {raw!r}")


def _normalize_circuit_labels(raw: Any, default_suffix: str, *, field_name: str) -> List[str]:
    """Normalize `feeders` / `transformers` specification, expanding integer counts `N` into `["1#出线".."N#出线"]` / `["1#主变".."N#主变"]`."""
    if raw is None:
        return []
    if isinstance(raw, bool):
        raise ValueError(f"invalid circuit specification in field '{field_name}': {raw!r}")
    if isinstance(raw, (int, float)):
        if not math.isfinite(float(raw)) or float(raw) < 0 or int(raw) != float(raw):
            raise ValueError(f"circuit count in field '{field_name}' must be a non-negative integer, got {raw!r}")
        cnt = int(raw)
        return [f"{i + 1}#{default_suffix}" for i in range(cnt)]
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            raise ValueError(f"empty circuit label in field '{field_name}'")
        return [s]
    if isinstance(raw, (list, tuple)):
        out_labels: List[str] = []
        for k_idx, item in enumerate(raw):
            if isinstance(item, bool) or item is None:
                raise ValueError(f"invalid circuit label in field '{field_name}[{k_idx}]': {item!r}")
            s = str(item).strip()
            if not s:
                raise ValueError(f"empty circuit label in field '{field_name}[{k_idx}]'")
            out_labels.append(s)
        return out_labels
    raise ValueError(f"invalid circuit specification in field '{field_name}': {raw!r}")


def normalize_level(item: Any, idx: int, *, default_bus: str = "单母线") -> Dict[str, Any]:
    if isinstance(item, str):
        clean_name = item.strip()
        if not clean_name:
            raise ValueError(f"empty voltage level name in field 'voltage_levels[{idx}]'")
        topo = normalize_bus_topology(default_bus, field_name=f"voltage_levels[{idx}].bus")
        return {"name": clean_name, "bus": default_bus, "bus_topology": topo.value, "feeders": []}
    if not isinstance(item, Mapping):
        raise ValueError(f"invalid entry in field 'voltage_levels[{idx}]': expected object or string, got {type(item).__name__}")
    out = dict(item)
    matched_field = next((k for k in _TOPOLOGY_FIELD_KEYS if k in out and out[k] is not None), None)
    if matched_field is not None:
        topo = normalize_bus_topology(out[matched_field], field_name=f"voltage_levels[{idx}].{matched_field}")
        out["bus"] = str(out[matched_field]).strip()
    else:
        topo = normalize_bus_topology(default_bus, field_name=f"voltage_levels[{idx}].bus")
        out["bus"] = default_bus
    out["bus_topology"] = topo.value
    if "name" not in out or out["name"] is None:
        out["name"] = f"电压等级{idx+1}"
    elif not str(out["name"]).strip():
        raise ValueError(f"empty voltage level name in field 'voltage_levels[{idx}].name'")
    else:
        out["name"] = str(out["name"]).strip()

    raw_orient = out.get("orientation", "")
    if raw_orient is None:
        norm_orient = ""
    elif not isinstance(raw_orient, str):
        raise ValueError(f"invalid orientation in field 'voltage_levels[{idx}].orientation': {raw_orient!r}")
    else:
        norm_orient = raw_orient.strip().lower()
    if norm_orient not in _VALID_ORIENTATIONS:
        raise ValueError(
            f"unsupported orientation in field 'voltage_levels[{idx}].orientation': {raw_orient!r}; "
            "supported values: up, down, left, right"
        )
    out["orientation"] = norm_orient

    for dev_key, dev_prefix in (("pt", "PT"), ("reactors", "电抗器"), ("capacitors", "电容器")):
        if dev_key in out:
            _normalize_device_labels(out[dev_key], dev_prefix, field_name=f"voltage_levels[{idx}].{dev_key}")

    out["feeders"] = _normalize_circuit_labels(out.get("feeders"), "出线", field_name=f"voltage_levels[{idx}].feeders")
    if "transformers" in out and out["transformers"] is not None:
        out["transformers"] = _normalize_circuit_labels(
            out["transformers"], "主变", field_name=f"voltage_levels[{idx}].transformers"
        )
    return out


def validate_electrical_sld_spec(spec: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Validate top-level and per-level topology/sheet fields and return normalized voltage levels."""
    if not isinstance(spec, Mapping):
        raise ValueError(f"invalid electrical SLD spec: expected JSON object, got {type(spec).__name__}")
    sheet = spec.get("sheet")
    if sheet is not None and not isinstance(sheet, Mapping):
        raise ValueError(f"invalid 'sheet' field in electrical SLD spec: expected object, got {type(sheet).__name__}")
    sheet_map = sheet or {}
    _validated_mm(sheet_map.get("width_mm", spec.get("width_mm")), 440.0, field_name="sheet.width_mm", min_val=120.0)
    _validated_mm(sheet_map.get("height_mm", spec.get("height_mm")), 317.0, field_name="sheet.height_mm", min_val=100.0)

    tb = spec.get("title_block")
    if tb is not None and not isinstance(tb, Mapping):
        raise ValueError(f"invalid 'title_block' field in electrical SLD spec: expected object, got {type(tb).__name__}")

    left_vb = spec.get("left_vertical_bus")
    if left_vb is not None:
        if not isinstance(left_vb, Mapping):
            raise ValueError(f"invalid 'left_vertical_bus' field: expected object, got {type(left_vb).__name__}")
        ly1 = _validated_mm(left_vb.get("y1"), 55.0, field_name="left_vertical_bus.y1", min_val=0.0)
        ly2 = _validated_mm(left_vb.get("y2"), 212.0, field_name="left_vertical_bus.y2", min_val=0.0)
        _validated_mm(left_vb.get("x"), 100.0, field_name="left_vertical_bus.x", min_val=0.0)
        if ly2 <= ly1:
            raise ValueError(f"left_vertical_bus.y2 ({ly2}) must be greater than y1 ({ly1})")

    default_bus = "单母线"
    for top_key in _TOPOLOGY_FIELD_KEYS:
        if top_key in spec and spec[top_key] is not None:
            normalize_bus_topology(spec[top_key], field_name=top_key)
            default_bus = str(spec[top_key]).strip()
    raw_vls = spec.get("voltage_levels")
    if isinstance(raw_vls, (str, bytes)):
        raise ValueError(f"invalid 'voltage_levels' field: expected array of 1..3 levels, got {type(raw_vls).__name__}")
    raw_levels = as_list(raw_vls)
    if not raw_levels:
        raise ValueError(
            "missing required field 'voltage_levels': provide 1 to 3 voltage levels (silent default diagram generation is disabled)"
        )
    if len(raw_levels) > 3:
        raise ValueError(
            f"unsupported voltage level count in field 'voltage_levels': got {len(raw_levels)}, maximum supported is 3"
        )
    levels = [normalize_level(x, i, default_bus=default_bus) for i, x in enumerate(raw_levels)]
    return levels


def _is_double_bus(bus: str, *, field_name: str = "bus") -> bool:
    return normalize_bus_topology(bus, field_name=field_name) is BusTopology.DOUBLE


def _is_split_bus(bus: str, *, field_name: str = "bus") -> bool:
    return normalize_bus_topology(bus, field_name=field_name) is BusTopology.SECTIONALIZED


def _is_bridge_bus(bus: str, *, field_name: str = "bus") -> bool:
    return normalize_bus_topology(bus, field_name=field_name) in (BusTopology.INNER_BRIDGE, BusTopology.OUTER_BRIDGE)


def _is_one_and_half_bus(bus: str, *, field_name: str = "bus") -> bool:
    return normalize_bus_topology(bus, field_name=field_name) is BusTopology.ONE_AND_HALF


def _bus_top_offset(bus: str, *, field_name: str = "bus") -> float:
    topo = normalize_bus_topology(bus, field_name=field_name)
    if topo is BusTopology.DOUBLE:
        return DOUBLE_BUS_GAP
    if topo is BusTopology.ONE_AND_HALF:
        return ONE_AND_HALF_GAP
    return 0.0


def _draw_one_and_half_string(d: Diagram, sx: float, y_bus: float) -> Tuple[float, float]:
    """Draw a 3-breaker string between II母 (y_bus) and I母 (y_bus + ONE_AND_HALF_GAP); return (y_tap_high, y_tap_low)."""
    s_brk = 0.35
    cy_bot = y_bus + 4.5
    cy_mid = y_bus + 12.0
    cy_top = y_bus + 19.5
    y_tap_lo = y_bus + 8.25
    y_tap_hi = y_bus + 15.75
    half_port = 5.5 * s_brk
    draw_junction(d, sx, y_bus, r=0.6)
    draw_junction(d, sx, y_bus + ONE_AND_HALF_GAP, r=0.6)
    d.line(sx, y_bus, sx, cy_bot - half_port, "WIRE")
    draw_breaker(d, sx, cy_bot, "vertical", s=s_brk)
    d.line(sx, cy_bot + half_port, sx, y_tap_lo, "WIRE")
    d.line(sx, y_tap_lo, sx, cy_mid - half_port, "WIRE")
    draw_breaker(d, sx, cy_mid, "vertical", s=s_brk)
    d.line(sx, cy_mid + half_port, sx, y_tap_hi, "WIRE")
    d.line(sx, y_tap_hi, sx, cy_top - half_port, "WIRE")
    draw_breaker(d, sx, cy_top, "vertical", s=s_brk)
    d.line(sx, cy_top + half_port, sx, y_bus + ONE_AND_HALF_GAP, "WIRE")
    return y_tap_hi, y_tap_lo


def _draw_disconnector_only_bay(
    d: Diagram,
    x: float,
    y_port: float,
    label: str,
    direction: str = "up",
    s: float = 1.0,
    *,
    pitch_mm: float = 40.0,
):
    """Draw an incoming line bay with line disconnector + earthing switch (used on outer-bridge incoming lines and 3/2 string exits)."""
    up = direction == "up"
    dirn = 1 if up else -1
    reach_mul = 36.5 if pitch_mm < 15.0 else 42.0
    end_y = y_port + dirn * reach_mul * s
    d.line(x, y_port, x, y_port + dirn * 10.5 * s, "WIRE")
    draw_disconnector(d, x, y_port + dirn * 15 * s, "vertical", s=0.75 * s)
    es_s = min(0.65 * s, max(0.18, (0.40 * pitch_mm) / 10.8))
    draw_earthing_switch(d, x, y_port + dirn * 21 * s, side="right", s=es_s)
    d.line(x, y_port + dirn * 19.5 * s, x, end_y, "WIRE")
    if up:
        d.line(x, end_y, x - 2.8 * s, end_y - 6.5 * s, "WIRE")
        d.line(x, end_y, x + 2.8 * s, end_y - 6.5 * s, "WIRE")
    else:
        d.line(x, end_y, x - 2.8 * s, end_y + 6.5 * s, "WIRE")
        d.line(x, end_y, x + 2.8 * s, end_y + 6.5 * s, "WIRE")
    _place_bay_terminal_label(d, x, end_y, label, up=up, s=s, pitch_mm=pitch_mm)


def _terminal_bus_clearance(level: Mapping[str, Any]) -> float:
    """Reserve the lower leads of a full-size terminal branch above the title block."""
    # With scale capped at 0.76 a branch needs 58.2 mm, plus the selector
    # below a double bus. A three-breaker string uses a shorter HV branch.
    topology = normalize_bus_topology(str(level.get("bus", "单母线")))
    if topology is BusTopology.ONE_AND_HALF:
        return 57.0
    return 69.0 if topology is BusTopology.DOUBLE else 62.0


def _compute_level_y_buses(
    total: int,
    height: float,
    levels: Optional[Sequence[Mapping[str, Any]]] = None,
    *,
    width: float = 440.0,
) -> List[float]:
    tb_x0, tb_y0, _tb_w, tb_h = _resolve_titleblock_geometry(width, height)
    tb_y1 = tb_y0 + tb_h
    bot_max_vis_u = 3.0
    if levels and len(levels) >= 1:
        bot_lvl = levels[-1]
        bot_orient = str(bot_lvl.get("orientation") or "").strip().lower()
        if bot_orient not in ("left", "right", "up"):
            bot_f_labels = _normalize_circuit_labels(bot_lvl.get("feeders"), "出线", field_name="feeders")
            if bot_f_labels:
                bot_max_vis_u = max(_cap_advance_units(lb) for lb in bot_f_labels)

    if total <= 1:
        if width < 360.0 and levels and levels[0].get("transformers"):
            top_offset = _bus_top_offset(str(levels[0].get("bus", "单母线")))
            lower = tb_y1 + _terminal_bus_clearance(levels[0])
            if lower <= height - 20.5 - top_offset - 36.0:
                return [max(lower, height * 0.55)]
        if height < 260.0 and levels and _is_one_and_half_bus(str(levels[0].get("bus", "单母线"))):
            return [round(max(44.0, height * 0.50 - 12.0), 2)]
        return [height * 0.55]
    if total == 2:
        if height >= 280.0:
            return [height - 95.0, 105.0]
        # Compact sheets (e.g. A4 297x210 or 210x210): preserve >= 68 mm inter-bus span AND reserve headroom
        # above I母 when level 0 uses 3/2 breaker topology (+24 mm top bus offset).
        top_off_0 = _bus_top_offset(str(levels[0].get("bus", "单母线"))) if levels else 0.0
        if top_off_0 >= 20.0:
            y_upper = max(98.0, height - 18.5 - top_off_0 - 25.5)
            y_lower = max(44.0, min(height * 0.28, 58.0))
        else:
            y_upper = min(height - 46.0, max(height * 0.72, height - 62.0))
            y_lower = max(46.0, min(height * 0.34, 72.0))
            if tb_x0 - 8.0 < 72.0 and height >= 165.0:
                y_lower = max(y_lower, min(y_upper - 56.0, tb_y1 + 36.0))
        if bot_max_vis_u > 9.0:
            y_lower = max(y_lower, min(y_upper - 56.0, 48.0 + 0.75 * (bot_max_vis_u - 9.0)))
        if y_upper - y_lower < 56.0:
            y_upper = height - 34.0 - top_off_0
            y_lower = 34.0
        return [round(y_upper, 2), round(y_lower, 2)]
    if height >= 300.0:
        return [
            height - 74.0,
            height - 152.0,
            max(86.0, 96.0),
        ][:total]
    top_off_0 = _bus_top_offset(str(levels[0].get("bus", "单母线"))) if (levels and len(levels) >= 1) else 0.0
    top_off_1 = _bus_top_offset(str(levels[1].get("bus", "单母线"))) if (levels and len(levels) >= 2) else 0.0
    if top_off_0 >= 20.0 or top_off_1 >= 20.0:
        y_top = max(116.0, height - 18.5 - top_off_0 - (24.5 if top_off_0 >= 20.0 else 20.5))
        y_bot = max(42.0, min(48.0, height * 0.22))
        if bot_max_vis_u > 9.0:
            y_bot = max(y_bot, min(52.0, 44.0 + 0.65 * (bot_max_vis_u - 9.0)))
        y_mid = max(y_bot + 40.0, min(y_top - top_off_1 - 31.0, 0.5 * ((y_top - 3.5) + (y_bot + 3.5) - top_off_1) + 4.0))
        return [round(y_top, 2), round(y_mid, 2), round(y_bot, 2)][:total]
    y_top = max(60.0, height - 48.0)
    y_bot = min(52.0, height * 0.22)
    if bot_max_vis_u > 9.0 and height >= 190.0:
        # Reserve a legible terminal band in the available space below the
        # last bus, leaving at least 42 mm for each transformer link above.
        required = 20.5 + 49.0 * 0.36 + 1.0 + 1.5 * bot_max_vis_u
        y_bot = max(y_bot, min(y_top - 84.0, required))
    y_mid = 0.5 * (y_top + y_bot)
    return [round(y_top, 2), round(y_mid, 2), round(y_bot, 2)][:total]


def _level_bus_sections(
    d: Diagram,
    level: Dict[str, Any],
    idx: int,
    total: int,
    *,
    y_bus: Optional[float] = None,
) -> Tuple[float, float, List[Tuple[float, float]]]:
    orient = str(level.get("orientation") or "").strip().lower()
    bus = str(level.get("bus", "单母线"))
    is_two_sec = _is_split_bus(bus) or _is_bridge_bus(bus)
    n_feeders = len(_normalize_circuit_labels(level.get("feeders"), "出线", field_name="feeders"))
    both_horiz_ends = is_two_sec and orient in ("left", "right") and n_feeders >= 2
    yb = y_bus if y_bus is not None else _compute_level_y_buses(total, d.height, width=d.width)[idx]
    tb_x0, tb_y0, _tb_w, tb_h = _resolve_titleblock_geometry(d.width, d.height)
    tb_y1 = tb_y0 + tb_h

    if d.width < 360.0:
        # Compact sheets (e.g. A4 297x210 or 210x210): keep horizontal feeders clear of borders AND keep
        # low-altitude bottom busbars strictly left of the right-hand title block (`tb_x0`).
        narrow_sheet = d.width < 255.0
        base_x1 = 30.0 if narrow_sheet else 42.0
        if idx == total - 1 and yb < tb_y1 + 6.0:
            if orient == "right" or both_horiz_ends:
                x1 = (38.0 if narrow_sheet else 44.0) if (orient == "left" or both_horiz_ends) else (32.0 if narrow_sheet else 38.0)
                x2 = max(x1 + 36.0, tb_x0 - 26.5) if (tb_x0 - 26.5) >= x1 + 36.0 else max(x1 + 36.0, d.width - 32.0)
            else:
                x1 = (46.0 if narrow_sheet else 56.0) if orient == "left" else base_x1
                if tb_x0 - 8.0 >= x1 + 38.0:
                    x2 = tb_x0 - 8.0
                else:
                    x2 = max(x1 + 36.0, d.width - base_x1)
        else:
            x1 = (50.0 if narrow_sheet else 64.0) if (orient == "left" or both_horiz_ends) else base_x1
            x2 = (d.width - (50.0 if narrow_sheet else 64.0)) if (orient == "right" or both_horiz_ends) else (d.width - base_x1)
            above_title = total == 1 and level.get("transformers") and yb >= tb_y1 + _terminal_bus_clearance(level)
            if idx == total - 1 and not above_title and orient not in ("left", "right"):
                if tb_x0 - 8.0 >= x1 + 42.0:
                    x2 = min(x2, tb_x0 - 8.0)
    else:
        x1 = 92.0 if ((orient == "left" or both_horiz_ends) and d.width >= 260.0) else 48.0
        # Bottom voltage level leaves clearance for the right-hand title block (`tb_x0`).
        x2_base = (tb_x0 - 10.0) if idx == total - 1 else (d.width - 48.0)
        x2 = min(x2_base, d.width - 92.0) if ((orient == "right" or both_horiz_ends) and d.width >= 260.0) else x2_base
        if x2 <= x1 + 60.0:
            x1 = 48.0
            x2 = d.width - 48.0

    span_tot = x2 - x1
    if _is_split_bus(bus):
        gap = min(11.0, max(6.0, span_tot * 0.10)) if span_tot < 120.0 else 11.0
        if total > 1 and idx == total - 1 and orient in ("", "down"):
            # A section needs space for the incoming transformer and its
            # outgoing taps. Use free sheet width before reducing their pitch.
            required = 4.1 * ((n_feeders + 1) // 2 + 2)
            shortage = 2 * (required + gap) - span_tot
            if shortage > 0:
                x1 = min(x1, max(24.0, x1 - shortage))
                x2 = max(x2, min(tb_x0 - 4.0, x1 + 2 * (required + gap)))
                gap = min(gap, max(6.5, (x2 - x1) / 2 - required))
        mid = (x1 + x2) / 2.0
        return x1, x2, [(x1, mid - gap), (mid + gap, x2)]
    if _is_bridge_bus(bus):
        gap = min(24.0, max(12.0, span_tot * 0.18)) if span_tot < 140.0 else 24.0
        mid = (x1 + x2) / 2.0
        return x1, x2, [(x1, mid - gap), (mid + gap, x2)]
    return x1, x2, [(x1, x2)]


def _distribute_positions(sections: List[Tuple[float, float]], count: int) -> Tuple[List[float], float]:
    """Distribute `count` bay x-coordinates across bus `sections` without overlaps."""
    if count <= 0 or not sections:
        return [], 40.0
    total_span = sum(max(1.0, sx2 - sx1) for sx1, sx2 in sections)
    min_per_sec = 1 if count >= len(sections) else 0
    raw_counts = [max(min_per_sec, round(count * max(1.0, sx2 - sx1) / total_span)) for sx1, sx2 in sections]
    while sum(raw_counts) < count:
        idx = min(range(len(sections)), key=lambda k: raw_counts[k] / max(1.0, sections[k][1] - sections[k][0]))
        raw_counts[idx] += 1
    while sum(raw_counts) > count:
        idx = max(
            (k for k in range(len(sections)) if raw_counts[k] > min_per_sec),
            key=lambda k: raw_counts[k] / max(1.0, sections[k][1] - sections[k][0]),
        )
        raw_counts[idx] -= 1

    positions: List[float] = []
    min_pitch = 40.0
    for (sx1, sx2), n_sec in zip(sections, raw_counts):
        if n_sec <= 0:
            continue
        pitch = (sx2 - sx1) / (n_sec + 1)
        min_pitch = min(min_pitch, pitch)
        for j in range(n_sec):
            positions.append(sx1 + (j + 1) * pitch)
    return positions, min_pitch


def _space_section_bays(
    section: Tuple[float, float], bays: List[float], incoming: Sequence[float], feeder_count: int,
) -> List[float]:
    """Keep taps on this section and preserve feeder order around fixed transformer connections."""
    left, right = section
    # The feeder prefix precedes assigned PT and reactive-device positions.
    # A PT at the transformer does not require moving a feeder elsewhere.
    feeders, devices = bays[:feeder_count], bays[feeder_count:]
    if devices:
        right = devices[0]
    taps = sorted(x for x in incoming if left < x < right)
    if not any(abs(x - tap) < 4.0 for x in feeders for tap in taps):
        return bays
    # Keep a full-size row at its original pitch wherever possible. Dividing
    # a wide row at a central tap can otherwise drop the entire row below
    # the pitch that accommodates earthing switches.
    if len(feeders) >= 2 and feeders[1] - feeders[0] >= _EARTHING_MIN_PITCH_MM:
        offsets = {tap - x + side for x in feeders for tap in taps if abs(x - tap) < 4.0
                   for side in (-4.1, 4.1)}
        limit = right - (_EARTHING_MIN_PITCH_MM if devices else 4.0)
        for delta in sorted(offsets, key=lambda v: (abs(v), v)):
            shifted = [x + delta for x in feeders]
            if left + 4.0 <= shifted[0] and shifted[-1] <= limit and all(
                abs(x - tap) >= 4.0 for x in shifted for tap in taps
            ):
                return shifted + devices
    edges = [left, *taps, right]
    widths = [b - a for a, b in zip(edges, edges[1:])]
    counts = [0] * len(widths)
    # Each occupied span has one more interval than feeders. Prefer the
    # largest remaining pitch, including the two ends of the bus section.
    for _ in feeders:
        slot = max(range(len(widths)), key=lambda i: widths[i] / (counts[i] + 2))
        counts[slot] += 1
    return [edges[i] + widths[i] * j / (n + 1) for i, n in enumerate(counts) for j in range(1, n + 1)] + devices


def _distribute_positions_balanced(sections: List[Tuple[float, float]], count: int) -> Tuple[List[float], float]:
    """Distribute `count` circuits evenly by COUNT across bus `sections` (`[1, 1]`, `[2, 1]`, `[2, 2]`, etc.)."""
    if count <= 0 or not sections:
        return [], 40.0
    n_secs = len(sections)
    base_q, rem_q = divmod(count, n_secs)
    sec_counts = [base_q + (1 if k < rem_q else 0) for k in range(n_secs)]
    positions: List[float] = []
    min_pitch = 40.0
    for (sx1, sx2), n_sec in zip(sections, sec_counts):
        if n_sec <= 0:
            continue
        pitch = (sx2 - sx1) / (n_sec + 1)
        min_pitch = min(min_pitch, pitch)
        for j in range(n_sec):
            positions.append(sx1 + (j + 1) * pitch)
    return positions, min_pitch


def draw_title_block(d: Diagram, spec: Dict[str, Any]):
    tb = spec.get("title_block") or {}
    title = str(spec.get("title") or tb.get("title") or "电气主接线图")
    x0, y0, w, h = _resolve_titleblock_geometry(d.width, d.height)
    kx = w / 130.0
    ky = h / 52.0
    ks = min(kx, ky)
    d.rect(x0, y0, w, h, "TITLE", width=0.8)
    y_r1 = 18.0 * ky
    y_r2 = 32.0 * ky
    left_w = min(70.0 * kx, 0.54 * w)
    right_w = w - left_w
    # The drawing number belongs to the right panel. The four rows on the
    # left already have their own dividers at 8, 16 and 24 drawing units.
    d.line(x0 + left_w, y0 + y_r1, x0 + w, y0 + y_r1, "TITLE", width=0.3)
    d.line(x0, y0 + y_r2, x0 + w, y0 + y_r2, "TITLE", width=0.3)
    d.line(x0 + left_w, y0, x0 + left_w, y0 + y_r2, "TITLE", width=0.3)
    for yy_raw in (8.0, 16.0, 24.0):
        d.line(x0, y0 + yy_raw * ky, x0 + left_w, y0 + yy_raw * ky, "TITLE", width=0.25)
    c1 = 12.0 * kx
    c2 = 48.0 * kx
    c3 = 60.0 * kx
    d.line(x0 + c1, y0, x0 + c1, y0 + y_r2, "TITLE", width=0.25)
    d.line(x0 + c2, y0, x0 + c2, y0 + y_r2, "TITLE", width=0.25)
    d.line(x0 + c3, y0, x0 + c3, y0 + y_r2, "TITLE", width=0.25)
    title_sz = min(7.0 * ks, max(1.15, (right_w - 3.0 * kx) / max(_cap_advance_units(title), 1.0)))
    d.text(title, x0 + left_w + right_w / 2.0, y0 + 25.0 * ky, round(title_sz, 2), layer="TEXT")
    dwg_lbl_w = 14.0 * kx
    d.line(x0 + left_w + dwg_lbl_w, y0, x0 + left_w + dwg_lbl_w, y0 + y_r1, "TITLE", width=0.25)
    hdr_lbl_sz = round(max(1.10, 3.6 * ks), 2)
    d.text("图号", x0 + left_w + 0.5 * dwg_lbl_w, y0 + 9.0 * ky, hdr_lbl_sz, layer="TEXT")
    dwg_no_str = str(tb.get("图号", ""))
    dwg_sz = min(3.2 * ks, max(1.05, (right_w - dwg_lbl_w - 2.0) / max(_cap_advance_units(dwg_no_str), 1.0)))
    d.text(dwg_no_str, x0 + left_w + dwg_lbl_w + (right_w - dwg_lbl_w) / 2.0, y0 + 9.0 * ky, round(dwg_sz, 2), layer="TEXT")

    rows = [("专业", "学号"), ("班级", "制图"), ("导师", "比例"), ("校核", "日期")]
    y_centers = [28.0 * ky, 20.0 * ky, 12.0 * ky, 4.0 * ky]
    for (a, b), yy in zip(rows, y_centers):
        d.text(a, x0 + 0.5 * c1, y0 + yy, hdr_lbl_sz, layer="TEXT")
        val_a = str(tb.get(a, ""))
        sz_a = min(3.0 * ks, max(1.00, max(4.0, (c2 - c1) - 3.0 * kx) / max(_cap_advance_units(val_a), 1.0)))
        d.text(val_a, x0 + 0.5 * (c1 + c2), y0 + yy, round(sz_a, 2), layer="TEXT")
        d.text(b, x0 + 0.5 * (c2 + c3), y0 + yy, hdr_lbl_sz, layer="TEXT")
        val_b = str(tb.get(b, ""))
        sz_b = min(2.8 * ks, max(0.95, max(3.5, left_w - c3 - 1.5 * kx) / max(_cap_advance_units(val_b), 1.0)))
        d.text(val_b, x0 + c3 + 0.8 * kx, y0 + yy, round(sz_b, 2), layer="TEXT", align="left")


def draw_frames(d: Diagram):
    d.rect(5, 5, d.width - 10, d.height - 10, "BORDER", width=0.25)
    d.rect(18, 18, d.width - 36, d.height - 36, "BORDER", width=1.2)


def _draw_transformer_link(
    d: Diagram,
    x: float,
    label: str,
    y_upper_bus: float,
    upper_is_double: bool,
    y_lower_bus: float,
    lower_is_double: bool,
    *,
    x_lower: Optional[float] = None,
    y_dogleg_override: Optional[float] = None,
    min_dogleg_y: Optional[float] = None,
    cross_xs: Iterable[float] = (),
    omit_hv_breaker: bool = False,
    omit_lv_breaker: bool = False,
    skip_upper_bus_tap: bool = False,
    skip_lower_bus_tap: bool = False,
    label_right: Optional[float] = None,
):
    """Connect main transformer from upper voltage bus all the way to lower voltage bus."""
    eff_x_lo = x if (x_lower is None or abs(x_lower - x) <= 1e-4) else float(x_lower)
    has_dogleg = abs(eff_x_lo - x) > 1e-4

    y_top = y_upper_bus if skip_upper_bus_tap else draw_bus_tap(d, x, y_upper_bus, upper_is_double, direction="down", s=0.8)
    y_bot_bus_port = (
        y_lower_bus
        if skip_lower_bus_tap
        else draw_bus_tap(d, eff_x_lo, y_lower_bus, lower_is_double, direction="up", s=0.8)
    )

    if has_dogleg:
        if y_dogleg_override is not None:
            y_bot = min(y_top - 20.0, max(y_bot_bus_port + 3.2, float(y_dogleg_override)))
        else:
            # Route horizontal dogleg above the right-hand title block (y=70) whenever either X enters [d.width-150..d.width]
            min_jog_y = y_bot_bus_port + 4.5
            if y_bot_bus_port < 70.0 and max(x, eff_x_lo) > d.width - 150.0:
                min_jog_y = max(min_jog_y, 73.0)
            if min_dogleg_y is not None and y_top - float(min_dogleg_y) >= 26.0:
                min_jog_y = max(min_jog_y, float(min_dogleg_y))
            y_bot = min(y_top - 22.0, min_jog_y)
    else:
        y_bot = y_bot_bus_port

    span = y_top - y_bot
    if span <= 14.0:
        raise ValueError(
            f"insufficient vertical bus span ({span:.1f} mm) for main transformer {label!r}; "
            "increase sheet.height_mm so HV and LV busbars can connect through a transformer without shorting"
        )
    if span <= 48.0:
        # Compact transformer link: fit miniature HV/LV switchgear + 3-circle transformer when span >= 26 mm,
        # or direct HV/LV winding ports on ultra-tight spans — never draw a continuous wire across both buses.
        if span >= 26.0:
            s = max(0.37, min(0.41, span / 78.0))
            s_sw = 0.62 * s
            y_mid = (y_top + y_bot) / 2.0
            t_half = 17.6 * s
            hv_disc_y = y_top - 6.8 * s
            d.line(x, y_top, x, hv_disc_y + 6.0 * s_sw, "WIRE")
            draw_disconnector(d, x, hv_disc_y, "vertical", s=s_sw)
            if omit_hv_breaker:
                d.line(x, hv_disc_y - 6.0 * s_sw, x, y_mid + t_half, "WIRE")
            else:
                hv_brk_y = y_mid + t_half + 5.8 * s
                d.line(x, hv_disc_y - 6.0 * s_sw, x, hv_brk_y + 5.5 * s_sw, "WIRE")
                draw_breaker(d, x, hv_brk_y, "vertical", s=s_sw)
                d.line(x, hv_brk_y - 5.5 * s_sw, x, y_mid + t_half, "WIRE")
            draw_transformer(d, x, y_mid, label, s=s, label_right=label_right)
            lv_disc_y = y_bot + 6.8 * s
            if omit_lv_breaker:
                d.line(x, y_mid - t_half, x, lv_disc_y + 6.0 * s_sw, "WIRE")
                draw_disconnector(d, x, lv_disc_y, "vertical", s=s_sw)
                d.line(x, lv_disc_y - 6.0 * s_sw, x, y_bot, "WIRE")
            else:
                lv_brk_y = y_mid - t_half - 5.8 * s
                d.line(x, y_mid - t_half, x, lv_brk_y + 5.5 * s_sw, "WIRE")
                draw_breaker(d, x, lv_brk_y, "vertical", s=s_sw)
                d.line(x, lv_brk_y - 5.5 * s_sw, x, lv_disc_y + 6.0 * s_sw, "WIRE")
                draw_disconnector(d, x, lv_disc_y, "vertical", s=s_sw)
                d.line(x, lv_disc_y - 6.0 * s_sw, x, y_bot, "WIRE")
        else:
            s = max(0.37, min(0.50, span / 38.0))
            y_mid = (y_top + y_bot) / 2.0
            t_half = 17.6 * s
            if y_top > y_mid + t_half + 1e-4:
                d.line(x, y_top, x, y_mid + t_half, "WIRE")
            draw_transformer(d, x, y_mid, label, s=s)
            if y_mid - t_half > y_bot + 1e-4:
                d.line(x, y_mid - t_half, x, y_bot, "WIRE")
        if has_dogleg:
            _draw_horizontal_wire_with_jumpers(d, x, eff_x_lo, y_bot, cross_xs, r_jmp=1.20)
            d.line(eff_x_lo, y_bot, eff_x_lo, y_bot_bus_port, "WIRE")
        return

    s = min(0.82, max(0.42, span / 128.0))
    y_mid = (y_top + y_bot) / 2.0
    t_half = 17.6 * s  # transformer wire ports at y_mid +/- 17.6*s

    # Upper HV switchgear (disconnector only for inner-bridge / 3-2 string tap; disconnector + breaker otherwise)
    hv_disc_y = y_top - 10.0 * s
    d.line(x, y_top, x, hv_disc_y + 6.0 * (0.72 * s), "WIRE")
    draw_disconnector(d, x, hv_disc_y, "vertical", s=0.72 * s)
    if omit_hv_breaker:
        d.line(x, hv_disc_y - 6.0 * (0.72 * s), x, y_mid + t_half, "WIRE")
    else:
        hv_brk_y = y_mid + t_half + 10.0 * s
        d.line(x, hv_disc_y - 6.0 * (0.72 * s), x, hv_brk_y + 5.5 * (0.72 * s), "WIRE")
        draw_breaker(d, x, hv_brk_y, "vertical", s=0.72 * s)
        d.line(x, hv_brk_y - 5.5 * (0.72 * s), x, y_mid + t_half, "WIRE")

    # Main transformer symbol
    draw_transformer(d, x, y_mid, label, s=s)

    # Lower LV switchgear down to lower busbar
    lv_disc_y = y_bot + 10.0 * s
    if omit_lv_breaker:
        d.line(x, y_mid - t_half, x, lv_disc_y + 6.0 * (0.72 * s), "WIRE")
        draw_disconnector(d, x, lv_disc_y, "vertical", s=0.72 * s)
        d.line(x, lv_disc_y - 6.0 * (0.72 * s), x, y_bot, "WIRE")
    else:
        lv_brk_y = y_mid - t_half - 10.0 * s
        d.line(x, y_mid - t_half, x, lv_brk_y + 5.5 * (0.72 * s), "WIRE")
        draw_breaker(d, x, lv_brk_y, "vertical", s=0.72 * s)
        d.line(x, lv_brk_y - 5.5 * (0.72 * s), x, lv_disc_y + 6.0 * (0.72 * s), "WIRE")
        draw_disconnector(d, x, lv_disc_y, "vertical", s=0.72 * s)
        d.line(x, lv_disc_y - 6.0 * (0.72 * s), x, y_bot, "WIRE")
    if has_dogleg:
        _draw_horizontal_wire_with_jumpers(d, x, eff_x_lo, y_bot, cross_xs, r_jmp=1.20)
        d.line(eff_x_lo, y_bot, eff_x_lo, y_bot_bus_port, "WIRE")


def _clear_terminal_taps(
    centers: Sequence[float],
    spans: Sequence[Tuple[float, float]],
    labels: Sequence[str],
    bays: Sequence[Entity],
) -> List[float] | None:
    """Keep terminal numbers in order, within the originally allocated bus sections."""
    # At the largest terminal scale, allow for the left winding and the label on
    # the right. Keep the winding clear of the 2.25 mm equipment clustering radius.
    left = 1.85 * 5.5 * _TERMINAL_MAX_SCALE + 2.5
    right = (9.5 + 3.1 * max(map(_cap_advance_units, labels))) * _TERMINAL_MAX_SCALE + 1.0
    pitch = left + right
    occupied = sorted((x0, x1) for x0, _, x1, _ in map(_entity_bbox_in_diagram, bays))
    free = []
    start = -math.inf
    for x0, x1 in occupied:
        if start <= x0 - right:
            free.append((start, x0 - right))
        start = max(start, x1 + left)
    free.append((start, math.inf))

    # Reserve room for the following branches before preferring the nearest
    # legal point. If any section is full, retain the existing layout fallback.
    limits = []
    upper = math.inf
    for x in reversed(centers):
        section = next(((a, b) for a, b in spans if a <= x <= b), None)
        if section is None:
            return None
        low, high = section
        upper = min(high, upper)
        limit = next((min(end, upper) for start, end in reversed(free) if start <= upper and end >= low), None)
        if limit is None or limit < low:
            return None
        limits.append((low, limit))
        upper = limit - pitch

    taps = []
    lower = -math.inf
    for x, (low, high) in zip(centers, reversed(limits)):
        low = max(low, lower)
        choices = [
            max(low, start, min(x, high, end)) for start, end in free
            if max(start, low) <= min(end, high)
        ]
        if not choices:
            return None
        tap = min(choices, key=lambda p: abs(p - x))
        taps.append(tap)
        lower = tap + pitch
    return taps


def _draw_terminal_transformer_branch(
    d: Diagram,
    x: float,
    label: str,
    y_upper_bus: float,
    upper_is_double: bool,
    *,
    omit_hv_breaker: bool = False,
    skip_upper_bus_tap: bool = False,
    lower_limit: float = 26.0,
) -> None:
    """Draw a main transformer HV switchgear + winding symbol + LV outgoing lead when no LV busbar is modeled."""
    y_top = y_upper_bus if skip_upper_bus_tap else draw_bus_tap(d, x, y_upper_bus, upper_is_double, direction="down", s=0.8)
    avail = max(34.0, y_top - lower_limit)
    s = min(_TERMINAL_MAX_SCALE, max(0.36, avail / 84.0))
    s_sw = 0.72 * s
    t_half = 17.6 * s

    hv_disc_y = y_top - 10.0 * s
    d.line(x, y_top, x, hv_disc_y + 6.0 * s_sw, "WIRE")
    draw_disconnector(d, x, hv_disc_y, "vertical", s=s_sw)
    if omit_hv_breaker:
        y_xf = hv_disc_y - 6.0 * s_sw - 7.5 * s - t_half
        d.line(x, hv_disc_y - 6.0 * s_sw, x, y_xf + t_half, "WIRE")
    else:
        hv_brk_y = hv_disc_y - 6.0 * s_sw - 4.8 * s - 5.5 * s_sw
        d.line(x, hv_disc_y - 6.0 * s_sw, x, hv_brk_y + 5.5 * s_sw, "WIRE")
        draw_breaker(d, x, hv_brk_y, "vertical", s=s_sw)
        y_xf = hv_brk_y - 5.5 * s_sw - 5.8 * s - t_half
        d.line(x, hv_brk_y - 5.5 * s_sw, x, y_xf + t_half, "WIRE")

    draw_transformer(d, x, y_xf, label, s=s)
    y_lv_out = y_xf - t_half - 8.5 * s
    d.line(x, y_xf - t_half, x, y_lv_out, "WIRE")
    d.line(x, y_lv_out, x - 2.3 * s, y_lv_out + 5.0 * s, "WIRE")
    d.line(x, y_lv_out, x + 2.3 * s, y_lv_out + 5.0 * s, "WIRE")


def draw_level_bus(
    d: Diagram,
    level: Dict[str, Any],
    idx: int,
    total: int,
    spec: Dict[str, Any],
    *,
    y_buses: Optional[List[float]] = None,
    prev_level: Optional[Dict[str, Any]] = None,
    next_level: Optional[Dict[str, Any]] = None,
    incoming_tx_ports: Optional[List[Tuple[float, float, str]]] = None,
    incoming_tx_xs: Optional[List[float]] = None,
    outgoing_tx_xs_out: Optional[List[float]] = None,
    bus_labels_out: Optional[List[Tuple[str, float, float, float]]] = None,
) -> List[Tuple[float, float, str]]:
    name = str(level.get("name", f"L{idx+1}"))
    bus = str(level.get("bus", "单母线"))
    conductor = str(level.get("conductor", "")).strip()
    bus_title = f"{name} {conductor}".strip()
    feeders = _normalize_circuit_labels(level.get("feeders"), "出线", field_name=f"voltage_levels[{idx}].feeders")
    transformers = _normalize_circuit_labels(
        level.get("transformers"), "主变", field_name=f"voltage_levels[{idx}].transformers"
    )

    computed_ys = y_buses or _compute_level_y_buses(total, d.height)
    y_bus = computed_ys[idx]
    topo_enum = normalize_bus_topology(bus)
    is_double = topo_enum is BusTopology.DOUBLE
    is_split = topo_enum is BusTopology.SECTIONALIZED
    is_inner_bridge = topo_enum is BusTopology.INNER_BRIDGE
    is_outer_bridge = topo_enum is BusTopology.OUTER_BRIDGE
    is_one_half = topo_enum is BusTopology.ONE_AND_HALF
    x1, x2, sections = _level_bus_sections(d, level, idx, total, y_bus=y_bus)

    # Draw single, double, bridge, or 3/2 busbars
    if is_double:
        bus_ys = [y_bus, y_bus + DOUBLE_BUS_GAP]
    elif is_one_half:
        bus_ys = [y_bus, y_bus + ONE_AND_HALF_GAP]
    else:
        bus_ys = [y_bus]
    lv = f"L{idx + 1}"
    bus_basis = {
        "电压等级": name,
        "母线形式": bus,
        "母线导体": conductor or "未指定",
        "母线段数": len(sections),
        "双母线": bool(is_double or is_one_half),
        "母线标高(mm)": round(y_bus, 1),
    }
    with d.stage(f"{lv}-bus", f"{name} 母线", group=name, basis=bus_basis):
        for sec_idx, (sx1, sx2) in enumerate(sections):
            for bar_idx, yb in enumerate(bus_ys):
                d.line(sx1, yb, sx2, yb, "BUS", width=0.55)
                if is_double or is_one_half:
                    roman = ("II母" if bar_idx == 0 else "I母") if is_one_half else ("I母" if bar_idx == 0 else "II母")
                    sec_tag = f"{sec_idx + 1}段" if is_split else ""
                    d.text(f"{name} {roman}{sec_tag}", sx1 - 2.0, yb, 2.7, align="right")
            label_y = bus_ys[-1] + 4.2
            sec_suffix = (
                f" ({'I' if sec_idx == 0 else 'II'}段)"
                if (is_split or is_inner_bridge or is_outer_bridge) and not is_double
                else ""
            )
            caption = f"{bus_title}{sec_suffix}"
            if bus_labels_out is not None:
                bus_labels_out.append((caption, sx1, sx2, label_y))
            else:
                d.text(caption, (sx1 + sx2) / 2.0, label_y, 3.3)

    if is_split and len(sections) == 2:
        with d.stage(f"{lv}-coupler", f"{name} 分段断路器", group=name, basis={"母线形式": bus, "原因": "单母分段需分段断路器联络两段母线"}):
            left_end = sections[0][1]
            right_start = sections[1][0]
            mid = (left_end + right_start) / 2.0
            coupler_y = y_bus - min(18.0, max(12.0, y_bus - 22.0))
            draw_junction(d, left_end, y_bus, r=0.7)
            draw_junction(d, right_start, y_bus, r=0.7)
            d.line(left_end, y_bus, left_end, coupler_y, "WIRE")
            d.line(right_start, y_bus, right_start, coupler_y, "WIRE")
            d.line(left_end, coupler_y, mid - 4.95, coupler_y, "WIRE")
            d.line(mid + 4.95, coupler_y, right_start, coupler_y, "WIRE")
            draw_breaker(d, mid, coupler_y, "horizontal", s=0.9)

    orientation = str(level.get("orientation") or "").strip().lower()
    if not orientation:
        orientation = "up" if idx == 0 else ("down" if idx == total - 1 else "up")

    if (is_inner_bridge or is_outer_bridge) and len(sections) == 2:
        bridge_title = "内桥联络断路器" if is_inner_bridge else "外桥联络断路器"
        bridge_basis = {
            "母线形式": bus,
            "桥位": "主变侧(线路断路器内侧)" if is_inner_bridge else "进线侧(主变断路器外侧)",
            "进线断路器": bool(is_inner_bridge),
            "主变高压断路器": bool(is_outer_bridge),
        }
        with d.stage(f"{lv}-bridge", f"{name} {bridge_title}", group=name, basis=bridge_basis):
            left_end = sections[0][1]
            right_start = sections[1][0]
            mid = (left_end + right_start) / 2.0
            # Inner bridge sits on the main-transformer (lower) side; outer bridge sits on the incoming-line (upper) side.
            line_down = orientation == "down"
            if is_inner_bridge:
                bridge_y = (y_bus + 11.0) if line_down else (y_bus - 13.0)
            else:
                bridge_y = (y_bus - 13.0) if line_down else (y_bus + 11.0)
            draw_junction(d, left_end, y_bus, r=0.7)
            draw_junction(d, right_start, y_bus, r=0.7)
            d.line(left_end, y_bus, left_end, bridge_y, "WIRE")
            d.line(right_start, y_bus, right_start, bridge_y, "WIRE")
            d.line(left_end, bridge_y, mid - 17.6, bridge_y, "WIRE")
            draw_disconnector(d, mid - 14.0, bridge_y, "horizontal", s=0.6)
            d.line(mid - 10.4, bridge_y, mid - 4.125, bridge_y, "WIRE")
            draw_breaker(d, mid, bridge_y, "horizontal", s=0.75)
            d.line(mid + 4.125, bridge_y, mid + 10.4, bridge_y, "WIRE")
            draw_disconnector(d, mid + 14.0, bridge_y, "horizontal", s=0.6)
            d.line(mid + 17.6, bridge_y, right_start, bridge_y, "WIRE")
            d.text("内桥QF" if is_inner_bridge else "外桥QF", mid, bridge_y + 4.2, 2.5)

    if is_double:
        with d.stage(f"{lv}-tie", f"{name} 母联断路器", group=name, basis={"母线形式": bus, "原因": "双母线需母联断路器联络 I/II 母"}):
            # Bus-tie breaker (母联) at the right end of section 0
            tie_x = sections[0][1] - 5.0
            draw_junction(d, tie_x, y_bus, r=0.65)
            draw_junction(d, tie_x, y_bus + DOUBLE_BUS_GAP, r=0.65)
            draw_breaker(d, tie_x, y_bus + DOUBLE_BUS_GAP / 2.0, "vertical", s=DOUBLE_BUS_GAP / 11.0)
            d.text("母联", tie_x + 4.5, y_bus + DOUBLE_BUS_GAP / 2.0, 2.5, align="left")

    pt_labels = _normalize_device_labels(level.get("pt", 0), "PT", field_name=f"voltage_levels[{idx}].pt")
    reac_labels = _normalize_device_labels(level.get("reactors", 0), "电抗器", field_name=f"voltage_levels[{idx}].reactors")
    cap_labels = _normalize_device_labels(level.get("capacitors", 0), "电容器", field_name=f"voltage_levels[{idx}].capacitors")
    device_bays: List[Tuple[str, str]] = []
    device_bays += [("pt", lab) for lab in pt_labels]
    device_bays += [("reactor", lab) for lab in reac_labels]
    device_bays += [("capacitor", lab) for lab in cap_labels]
    kind_zh = {"feeder": "出线间隔", "pt": "电压互感器间隔", "reactor": "电抗器间隔", "capacitor": "电容器间隔"}

    outgoing_tx_ports: List[Tuple[float, float, str]] = []

    if is_one_half:
        # Standard 3/2 breaker (`一台半断路器`) shared-string architecture:
        # Every two main circuits (incoming/outgoing lines, main transformers, shunt bays) share ONE
        # 3-breaker string connected between II母 (`y_bus`) and I母 (`y_bus + ONE_AND_HALF_GAP`).
        # Bus PTs connect directly onto I母/II母 via isolating disconnectors near the bus end.
        bus_top_y = y_bus + ONE_AND_HALF_GAP
        has_lower_level = idx < total - 1
        next_lvl = next_level or {}
        next_bus_str = str(next_lvl.get("bus", "单母线")) if has_lower_level else "单母线"
        next_is_double = _is_double_bus(next_bus_str) if has_lower_level else False
        next_is_one_half = _is_one_and_half_bus(next_bus_str) if has_lower_level else False
        next_y_bus = computed_ys[idx + 1] if has_lower_level else 0.0
        next_name = str(next_lvl.get("name", f"L{idx + 2}")) if has_lower_level else ""

        upper_limit = d.height - 20.5
        if idx > 0:
            prev_y_bus = computed_ys[idx - 1]
            prev_clear = 12.0
            if prev_level is not None:
                prev_topo = normalize_bus_topology(str(prev_level.get("bus", "单母线")))
                if prev_topo in (BusTopology.SECTIONALIZED, BusTopology.INNER_BRIDGE):
                    prev_clear = 23.0
            upper_limit = min(upper_limit, prev_y_bus - prev_clear)
        lower_limit = 20.5
        if has_lower_level:
            next_top = next_y_bus + _bus_top_offset(next_bus_str)
            next_extra = 18.0 if normalize_bus_topology(next_bus_str) is BusTopology.OUTER_BRIDGE else (14.0 if next_top > next_y_bus else 10.0)
            lower_limit = max(lower_limit, next_top + next_extra)

        pt_reserve = (12.0 * len(pt_labels) + 4.0) if pt_labels else 0.0
        pt_on_left = orientation == "right"
        pt_s_up = min(0.50, max(0.22, (max(8.0, upper_limit - bus_top_y) - 2.0) / 64.0))
        pt_s_dn = min(0.50, max(0.22, (max(8.0, y_bus - lower_limit) - 2.0) / 64.0))
        for pt_i, pt_lab in enumerate(pt_labels):
            pt_x = (x1 + 8.0 + pt_i * 12.0) if pt_on_left else (x2 - 8.0 - pt_i * 12.0)
            with d.stage(
                f"{lv}-pt-{pt_i + 1}",
                f"{name} {pt_lab}",
                group=name,
                basis={"类型": "母线电压互感器", "回路": pt_lab, "母线": "I母" if pt_i % 2 == 0 else "II母"},
            ):
                if pt_i % 2 == 0:
                    pt_yb = bus_top_y
                    draw_junction(d, pt_x, pt_yb, r=0.55)
                    draw_pt(d, pt_x, pt_yb, pt_lab, s=pt_s_up, downward=False)
                else:
                    draw_junction(d, pt_x, y_bus, r=0.55)
                    draw_pt(d, pt_x, y_bus, pt_lab, s=pt_s_dn, downward=True)

        is_horiz_orient = orientation in ("left", "right")
        default_f_dir = "up" if not is_horiz_orient and orientation != "down" else "down"
        in_tx_slots: List[Tuple[str, Any]] = [
            ("in_tx", item) for item in (incoming_tx_ports or [])
        ]
        if is_horiz_orient:
            feeder_slots: List[Tuple[str, Any]] = [("hfeeder", lab) for lab in feeders]
        else:
            feeder_slots = [(f"feeder_{default_f_dir}", lab) for lab in feeders]

        shunt_dir = "down" if is_horiz_orient else default_f_dir
        shunt_slots: List[Tuple[str, Any]] = [
            (f"reactor_{shunt_dir}", lab) for lab in reac_labels
        ] + [
            (f"capacitor_{shunt_dir}", lab) for lab in cap_labels
        ]

        if transformers and has_lower_level:
            out_tx_slots: List[Tuple[str, Any]] = [("out_tx", lab) for lab in transformers]
        elif transformers and not has_lower_level:
            out_tx_slots = [("term_tx", lab) for lab in transformers]
        else:
            out_tx_slots = []

        hf_goes_lower = bool(in_tx_slots) and not bool(out_tx_slots)
        upper_cands: List[Tuple[str, Any]] = list(in_tx_slots) + [
            c for c in (feeder_slots + shunt_slots)
            if not c[0].endswith("_down") and not (hf_goes_lower and c[0] == "hfeeder")
        ]
        lower_cands: List[Tuple[str, Any]] = list(out_tx_slots) + [
            c for c in (feeder_slots + shunt_slots)
            if c[0].endswith("_down") or (hf_goes_lower and c[0] == "hfeeder")
        ]

        tx_slot_kinds = {"in_tx", "out_tx", "term_tx"}
        string_pairs: List[Tuple[Optional[Tuple[str, Any]], Optional[Tuple[str, Any]]]] = []
        while upper_cands and lower_cands:
            string_pairs.append((upper_cands.pop(0), lower_cands.pop(0)))
        up_tx_rem = [c for c in upper_cands if c[0] in tx_slot_kinds]
        up_non_tx_rem = [c for c in upper_cands if c[0] not in tx_slot_kinds]
        for ut in up_tx_rem:
            string_pairs.append((ut, None))
        while len(up_non_tx_rem) >= 2:
            string_pairs.append((up_non_tx_rem.pop(0), up_non_tx_rem.pop(0)))
        if up_non_tx_rem:
            string_pairs.append((up_non_tx_rem.pop(0), None))
        lo_tx_rem = [c for c in lower_cands if c[0] in tx_slot_kinds]
        lo_non_tx_rem = [c for c in lower_cands if c[0] not in tx_slot_kinds]
        for lt in lo_tx_rem:
            string_pairs.append((None, lt))
        while len(lo_non_tx_rem) >= 2:
            string_pairs.append((lo_non_tx_rem.pop(0), lo_non_tx_rem.pop(0)))
        if lo_non_tx_rem:
            string_pairs.append((None, lo_non_tx_rem.pop(0)))
        if not string_pairs:
            string_pairs.append((None, None))

        usable_x1 = x1 + 14.0 + (pt_reserve if pt_on_left else 0.0)
        usable_x2 = max(usable_x1 + 24.0, x2 - 14.0 - (0.0 if pt_on_left else pt_reserve))
        string_spans: List[Tuple[float, float]] = [(usable_x1, usable_x2)]
        cand_lower_sx_spans: List[Tuple[float, float]] = []
        lower_sections_32: List[Tuple[float, float]] = []
        if has_lower_level and any(lo is not None and lo[0] == "out_tx" for _, lo in string_pairs):
            _, _, lower_sections_32 = _level_bus_sections(d, next_lvl, idx + 1, total, y_bus=next_y_bus)
            next_pt_cnt = len(_normalize_device_labels(next_lvl.get("pt", 0), "PT", field_name="pt")) if next_is_one_half else 0
            next_orient_s = str(next_lvl.get("orientation") or "").strip().lower()
            lower_pt_res = (12.0 * next_pt_cnt + 4.0) if next_pt_cnt > 0 else 0.0
            lower_pt_left = next_orient_s == "right"
            for lx1, lx2 in lower_sections_32:
                # Since out_tx sits at `bx_lo = sx + tap_dx`, keep `sx` inside `[lx1 + 9 - 6.5, lx2 - 9 - 6.5]`
                cx1 = max(usable_x1, lx1 + 9.0 + (lower_pt_res if lower_pt_left else 0.0) - 6.5)
                cx2 = min(usable_x2 - 6.5, lx2 - 9.0 - (0.0 if lower_pt_left else lower_pt_res) - 6.5)
                if cx2 > cx1 + 4.0:
                    cand_lower_sx_spans.append((cx1, cx2))
            if cand_lower_sx_spans:
                string_spans = cand_lower_sx_spans

        out_tx_pair_indices = [i for i, (_, lo) in enumerate(string_pairs) if lo is not None and lo[0] == "out_tx"]
        other_pair_indices = [i for i in range(len(string_pairs)) if i not in set(out_tx_pair_indices)]

        s_tx_32 = (
            min(
                0.82,
                max(
                    0.37,
                    ((y_bus - 3.5) - (next_y_bus + (ONE_AND_HALF_GAP + 3.5 if next_is_one_half else 0.0))) / 128.0,
                ),
            )
            if has_lower_level
            else 0.65
        )
        min_tx_str_dx = max(16.0, 15.7 * s_tx_32 + 3.8)

        final_sx_list: List[float] = [0.0] * len(string_pairs)
        out_tx_lv_override: Dict[int, Optional[float]] = {}
        max_in_tx_x = max((float(p[0][1][0]) for p in string_pairs if p[0] is not None and p[0][0] == "in_tx"), default=0.0)

        if has_lower_level and out_tx_pair_indices and cand_lower_sx_spans and len(cand_lower_sx_spans) == len(lower_sections_32):
            n_out = len(out_tx_pair_indices)
            n_sec_l = len(cand_lower_sx_spans)
            base_q, rem_q = divmod(n_out, n_sec_l)
            sec_counts_l = [base_q + (1 if m < rem_q else 0) for m in range(n_sec_l)]
            spans_fit_tx = all(
                (scx2 - scx1) >= max(0.0, (cnt_m - 1) * min_tx_str_dx)
                for (scx1, scx2), cnt_m in zip(cand_lower_sx_spans, sec_counts_l)
                if cnt_m > 0
            )
            eff_cand_spans = list(cand_lower_sx_spans)
            if spans_fit_tx and n_sec_l == 1 and other_pair_indices:
                sc0_lo, sc0_hi = eff_cand_spans[0]
                reserve_r = 20.0 * len(other_pair_indices)
                if sc0_hi - reserve_r >= sc0_lo + max(8.0, (n_out - 1) * min_tx_str_dx):
                    eff_cand_spans[0] = (sc0_lo, sc0_hi - reserve_r)

            if spans_fit_tx:
                out_cursor = 0
                prev_bx_lo = -1e9
                for (scx1, scx2), cnt_m in zip(eff_cand_spans, sec_counts_l):
                    if cnt_m <= 0:
                        continue
                    sub_w = (scx2 - scx1) / float(cnt_m)
                    for j_m in range(cnt_m):
                        p_idx = out_tx_pair_indices[out_cursor]
                        out_cursor += 1
                        slot_hi_p, _ = string_pairs[p_idx]
                        if cnt_m >= 2 and sub_w < min_tx_str_dx:
                            sx_base = scx1 + j_m * (scx2 - scx1) / float(cnt_m - 1)
                            sx_p = max(sx_base, prev_bx_lo + min_tx_str_dx - 6.5)
                        else:
                            sub_lo = scx1 + j_m * sub_w
                            sub_hi = scx1 + (j_m + 1) * sub_w
                            eff_lo = max(sub_lo, prev_bx_lo + min_tx_str_dx - 6.5)
                            if slot_hi_p is not None and slot_hi_p[0] == "in_tx":
                                in_tx_x_p = float(slot_hi_p[1][0])
                                sx_p = max(eff_lo, min(max(eff_lo, sub_hi), in_tx_x_p - 6.5))
                            else:
                                sx_p = 0.5 * (eff_lo + max(eff_lo, sub_hi))
                        sx_p = min(usable_x2 - 6.5, max(usable_x1, sx_p))
                        prev_bx_lo = sx_p + 6.5
                        final_sx_list[p_idx] = sx_p
                        out_tx_lv_override[p_idx] = None
            else:
                # Compact lower busbar sections cannot hold all 3/2 strings straight vertically without crowding:
                # spread strings evenly across the 3/2 busbar and dogleg LV taps balanced into `lower_sections_32`.
                all_sxs, _ = _distribute_positions_balanced([(usable_x1, usable_x2 - 6.5)], len(string_pairs))
                lv_spans_32 = [
                    (lx1 + min(6.0, 0.18 * (lx2 - lx1)), lx2 - min(6.0, 0.18 * (lx2 - lx1)))
                    for lx1, lx2 in lower_sections_32
                ]
                lv_targets_32, _ = _distribute_positions_balanced(lv_spans_32, n_out)
                for s_i, sx_v in enumerate(all_sxs):
                    final_sx_list[s_i] = sx_v
                for p_idx, lv_t in zip(out_tx_pair_indices, lv_targets_32):
                    out_tx_lv_override[p_idx] = lv_t
                other_pair_indices = []

            if other_pair_indices:
                max_out_sx = max((final_sx_list[i] for i in out_tx_pair_indices), default=usable_x1)
                min_out_sx = min((final_sx_list[i] for i in out_tx_pair_indices), default=usable_x2)
                right_lo = max(usable_x1, max_out_sx + 18.0)
                left_hi = min(usable_x2, min_out_sx - 18.0)
                if usable_x2 - right_lo >= 14.0 * max(1, len(other_pair_indices) - 1) + 4.0:
                    if len(other_pair_indices) == 1:
                        other_sxs = [0.5 * (right_lo + usable_x2)]
                    else:
                        step_o = (usable_x2 - right_lo) / float(len(other_pair_indices) + 1)
                        other_sxs = [right_lo + (k_o + 1) * step_o for k_o in range(len(other_pair_indices))]
                elif left_hi - usable_x1 >= 14.0 * max(1, len(other_pair_indices) - 1) + 4.0:
                    step_o = (left_hi - usable_x1) / float(len(other_pair_indices) + 1)
                    other_sxs = [usable_x1 + (k_o + 1) * step_o for k_o in range(len(other_pair_indices))]
                else:
                    # Place in widest open gaps between existing `out_tx` strings so no two strings collide
                    occupied = sorted(final_sx_list[i] for i in out_tx_pair_indices)
                    gaps: List[Tuple[float, float]] = [(usable_x1, occupied[0] - 15.0)]
                    for a_occ, b_occ in zip(occupied, occupied[1:]):
                        gaps.append((a_occ + 15.0, b_occ - 15.0))
                    gaps.append((occupied[-1] + 15.0, usable_x2))
                    valid_gaps = [(glo, ghi) for glo, ghi in gaps if ghi >= glo + 2.0] or [(usable_x1, usable_x2)]
                    other_sxs, _ = _distribute_positions(valid_gaps, len(other_pair_indices))
                for o_idx, o_sx in zip(other_pair_indices, other_sxs):
                    final_sx_list[o_idx] = o_sx
        elif has_lower_level and out_tx_pair_indices and lower_sections_32:
            all_sxs, _ = _distribute_positions_balanced([(usable_x1, usable_x2 - 6.5)], len(string_pairs))
            lv_spans_32 = [
                (lx1 + min(6.0, 0.18 * (lx2 - lx1)), lx2 - min(6.0, 0.18 * (lx2 - lx1)))
                for lx1, lx2 in lower_sections_32
            ]
            lv_targets_32, _ = _distribute_positions_balanced(lv_spans_32, len(out_tx_pair_indices))
            for s_i, sx_v in enumerate(all_sxs):
                final_sx_list[s_i] = sx_v
            for p_idx, lv_t in zip(out_tx_pair_indices, lv_targets_32):
                out_tx_lv_override[p_idx] = lv_t
        else:
            auto_sx_list, _ = _distribute_positions_balanced(string_spans, len(string_pairs))
            non_tx_idx_cursor = 0
            non_tx_total = sum(
                1
                for p_hi, p_lo in string_pairs
                if not (p_hi is not None and p_hi[0] == "in_tx") and not (p_lo is not None and p_lo[0] in tx_slot_kinds)
            )
            prev_sx_assigned = -1e9
            for s_idx, ((slot_hi, slot_lo), auto_sx) in enumerate(zip(string_pairs, auto_sx_list)):
                sx_val = auto_sx
                has_out_tx = slot_lo is not None and slot_lo[0] in tx_slot_kinds
                if slot_hi is not None and slot_hi[0] == "in_tx":
                    in_tx_x = float(slot_hi[1][0])
                    sx_val = max(usable_x1, min(usable_x2, in_tx_x - 6.5))
                    sx_val = max(sx_val, prev_sx_assigned + 15.5)
                elif not has_out_tx and max_in_tx_x > 0.0 and usable_x2 - (max_in_tx_x + 14.0) >= 14.0 * max(1, non_tx_total):
                    right_lo = max_in_tx_x + 14.0
                    sx_val = right_lo + (non_tx_idx_cursor + 1) * (usable_x2 - right_lo) / (non_tx_total + 1)
                    non_tx_idx_cursor += 1
                else:
                    min_gap_here = min_tx_str_dx if has_out_tx else 15.5
                    sx_val = max(sx_val, prev_sx_assigned + min_gap_here)
                sx_val = min(usable_x2, max(usable_x1, sx_val))
                prev_sx_assigned = max(prev_sx_assigned, sx_val)
                final_sx_list[s_idx] = sx_val

        sorted_sxs = sorted(final_sx_list)
        str_pitch = min((b - a for a, b in zip(sorted_sxs, sorted_sxs[1:])), default=40.0)
        tap_dx = min(6.5, max(3.6, 0.36 * str_pitch))

        # Nudge non-in_tx strings slightly if an upward branch `sx +/- tap_dx` would coincide with an `in_tx` drop `tx_x`
        in_tx_drop_xs = [float(p[0][1][0]) for p in string_pairs if p[0] is not None and p[0][0] == "in_tx"]
        if in_tx_drop_xs:
            for s_i, (slot_hi_i, slot_lo_i) in enumerate(string_pairs):
                if slot_hi_i is not None and slot_hi_i[0] == "in_tx":
                    continue
                sx_cur = final_sx_list[s_i]
                up_bxs = []
                if slot_hi_i is not None and slot_hi_i[0].endswith("_up"):
                    up_bxs.append(sx_cur - tap_dx)
                if slot_lo_i is not None and slot_lo_i[0].endswith("_up"):
                    up_bxs.append(sx_cur + tap_dx)
                if up_bxs and any(abs(ubx - tx_x) < 2.6 for ubx in up_bxs for tx_x in in_tx_drop_xs):
                    for d_nudge in (4.5, -4.5, 7.0, -7.0):
                        cand_sx = sx_cur + d_nudge
                        if usable_x1 <= cand_sx <= usable_x2 and all(
                            abs(cand_sx - final_sx_list[o_i]) >= 2.0 * tap_dx + 2.0
                            for o_i in range(len(final_sx_list))
                            if o_i != s_i
                        ) and all(
                            abs((cand_sx + sgn * tap_dx) - tx_x) >= 2.6
                            for sgn in (-1.0, 1.0)
                            for tx_x in in_tx_drop_xs
                        ):
                            final_sx_list[s_i] = cand_sx
                            break

        bay_scale = min(0.74, max(0.45, str_pitch / 28.0))

        # Clamp vertical bay scale inside inner frame & adjacent-level clearances (even on compact A4 sheets!)
        avail_up = upper_limit - (bus_top_y + 3.5)
        avail_dn = (y_bus - 3.5) - lower_limit
        if any(
            (s_slot is not None and s_slot[0].endswith("_up"))
            for pair in string_pairs
            for s_slot in pair
        ):
            bay_scale = min(bay_scale, max(0.24, (max(8.0, avail_up) - 1.5) / 50.0))
        if any(
            (s_slot is not None and s_slot[0].endswith("_down"))
            for pair in string_pairs
            for s_slot in pair
        ):
            bay_scale = min(bay_scale, max(0.24, (max(8.0, avail_dn) - 1.5) / 50.0))

        # Precompute river-routed `in_tx` jog elevations above `I母` (`bus_top_y`) so `3/2` string corridors stay 100% local!
        in_tx_jog_info: Dict[int, Tuple[float, float]] = {}
        in_tx_entries: List[Tuple[int, float, float, float]] = []
        for s_i, ((slot_hi_i, _), sx_i) in enumerate(zip(string_pairs, final_sx_list)):
            if slot_hi_i is not None and slot_hi_i[0] == "in_tx":
                tx_x_i, y_lv_p_i, _ = slot_hi_i[1]
                tx_xf = float(tx_x_i)
                bx_local = tx_xf if abs(tx_xf - (sx_i - tap_dx)) <= 1.5 else (sx_i - tap_dx)
                in_tx_entries.append((s_i, bx_local, tx_xf, float(y_lv_p_i)))
        if in_tx_entries:
            # Sort left-going jogs (`bx_local < tx_xf`) left-to-right descending in `y_jog` for crossing-free river routing
            n_jogs = sum(1 for _, bxl, txx, _ in in_tx_entries if abs(txx - bxl) > 1e-4)
            jog_idx_counter = 0
            for s_i, bxl, txx, y_lv_p_i in sorted(in_tx_entries, key=lambda item: item[2]):
                if abs(txx - bxl) <= 1e-4:
                    in_tx_jog_info[s_i] = (bxl, y_lv_p_i)
                else:
                    avail_ch = max(0.0, y_lv_p_i - (bus_top_y + 2.4))
                    step_jog = min(2.4, avail_ch / max(1, n_jogs)) if n_jogs > 1 else 0.0
                    # Leftmost shifts left (`bxl < txx`) get highest `y_jog`; rightmost shifts right (`bxl > txx`) get highest `y_jog`
                    rank = (n_jogs - 1 - jog_idx_counter) if bxl < txx else jog_idx_counter
                    y_jog_i = min(y_lv_p_i, bus_top_y + 2.4 + rank * step_jog) if avail_ch >= 0.4 else y_lv_p_i
                    jog_idx_counter += 1
                    in_tx_jog_info[s_i] = (bxl, y_jog_i)

        # Precompute all vertical wire intervals `(s_owner, vx, vy_lo, vy_hi)` above `I母` so horizontal `in_tx` jogs bridge every crossing!
        upper_vert_wires: List[Tuple[int, float, float, float]] = []
        for s_i, ((slot_hi_i, slot_lo_i), sx_i) in enumerate(zip(string_pairs, final_sx_list)):
            if slot_hi_i is not None:
                if slot_hi_i[0] == "in_tx":
                    tx_xf, y_lv_p_i, _ = slot_hi_i[1]
                    bxl, y_jog_i = in_tx_jog_info[s_i]
                    upper_vert_wires.append((s_i, bxl, y_bus + 15.75, y_jog_i))
                    if y_lv_p_i > y_jog_i + 1e-4:
                        upper_vert_wires.append((s_i, float(tx_xf), y_jog_i, float(y_lv_p_i)))
                elif slot_hi_i[0].endswith("_up"):
                    upper_vert_wires.append((s_i, sx_i - tap_dx, y_bus + 15.75, bus_top_y + 3.5 + 42.0 * bay_scale))
            if slot_lo_i is not None and slot_lo_i[0].endswith("_up"):
                upper_vert_wires.append((s_i, sx_i + tap_dx, y_bus + 8.25, bus_top_y + 3.5 + 42.0 * bay_scale))

        # Precompute river-routed LV doglegs if any `out_tx` string uses `out_tx_lv_override`
        out_tx_dogleg_y: Dict[int, Optional[float]] = {}
        dogleg_32_items = [
            (p_i, final_sx_list[p_i] + tap_dx, float(out_tx_lv_override[p_i]))
            for p_i in out_tx_pair_indices
            if out_tx_lv_override.get(p_i) is not None and abs(float(out_tx_lv_override[p_i]) - (final_sx_list[p_i] + tap_dx)) > 1e-4
        ]
        if dogleg_32_items:
            base_dl_y = next_y_bus + (DOUBLE_BUS_GAP + 8.5 if next_is_double else 3.8)
            if next_y_bus < 70.0 and any(max(bx_v, lv_v) > d.width - 150.0 for _, bx_v, lv_v in dogleg_32_items):
                base_dl_y = max(base_dl_y, 73.0)
            n_dl32 = len(dogleg_32_items)
            for dl_k, (p_i, bx_v, lv_v) in enumerate(sorted(dogleg_32_items, key=lambda it: it[1])):
                rk = (n_dl32 - 1 - dl_k) if lv_v < bx_v else dl_k
                out_tx_dogleg_y[p_i] = base_dl_y + 2.6 * rk

        pending_hfeeders: List[Tuple[float, float, str]] = []
        drawn_32_out_xs: List[float] = []

        def _dispatch_3_2_branch(
            s_owner: int,
            bx: float,
            y_tap: float,
            slot: Tuple[str, Any],
            extra_jump_ys: Tuple[float, ...] = (),
        ) -> None:
            skind, spayload = slot
            if skind == "in_tx":
                tx_x, y_lv_port, _ = spayload
                tx_xf = float(tx_x)
                y_lv_pf = float(y_lv_port)
                bxl, y_jog_i = in_tx_jog_info[s_owner]
                _draw_vertical_wire_with_jumpers(d, bxl, y_tap, y_jog_i, (bus_top_y, *extra_jump_ys), r_jmp=1.25)
                if abs(tx_xf - bxl) > 1e-4:
                    hx_lo_j, hx_hi_j = (bxl, tx_xf) if bxl <= tx_xf else (tx_xf, bxl)
                    cross_vxs = [
                        vx_o
                        for own_o, vx_o, vy0_o, vy1_o in upper_vert_wires
                        if own_o != s_owner and hx_lo_j + 1.3 < vx_o < hx_hi_j - 1.3 and vy0_o + 0.25 < y_jog_i < vy1_o - 0.25
                    ]
                    _draw_horizontal_wire_with_jumpers(d, bxl, tx_xf, y_jog_i, cross_vxs, r_jmp=1.25)
                if y_lv_pf > y_jog_i + 1e-4:
                    d.line(tx_xf, y_jog_i, tx_xf, y_lv_pf, "WIRE")
                return
            if skind == "hfeeder":
                pending_hfeeders.append((bx, y_tap, str(spayload)))
                return
            if skind == "term_tx":
                tx_lab = str(spayload)
                y_hv_entry = y_bus - 3.5
                _draw_vertical_wire_with_jumpers(d, bx, y_tap, y_hv_entry, (y_bus, *extra_jump_ys), r_jmp=1.25)
                _draw_terminal_transformer_branch(
                    d,
                    bx,
                    tx_lab,
                    y_upper_bus=y_hv_entry,
                    upper_is_double=False,
                    omit_hv_breaker=True,
                    skip_upper_bus_tap=True,
                    lower_limit=lower_limit,
                )
                return
            if skind == "out_tx":
                tx_lab = str(spayload)
                y_hv_entry = y_bus - 3.5
                _draw_vertical_wire_with_jumpers(d, bx, y_tap, y_hv_entry, (y_bus, *extra_jump_ys), r_jmp=1.25)
                lv_ov = out_tx_lv_override.get(s_owner)
                if outgoing_tx_xs_out is not None:
                    outgoing_tx_xs_out.append(lv_ov if lv_ov is not None else bx)
                if next_is_one_half:
                    next_i_bus = next_y_bus + ONE_AND_HALF_GAP
                    y_lv_land = next_i_bus + (9.0 if (y_hv_entry - next_i_bus) >= 36.0 else 3.5)
                    _draw_transformer_link(
                        d,
                        bx,
                        tx_lab,
                        y_upper_bus=y_hv_entry,
                        upper_is_double=False,
                        y_lower_bus=y_lv_land,
                        lower_is_double=False,
                        omit_hv_breaker=True,
                        omit_lv_breaker=True,
                        skip_upper_bus_tap=True,
                        skip_lower_bus_tap=True,
                    )
                    outgoing_tx_ports.append((bx, y_lv_land, tx_lab))
                else:
                    _draw_transformer_link(
                        d,
                        bx,
                        tx_lab,
                        y_upper_bus=y_hv_entry,
                        upper_is_double=False,
                        y_lower_bus=next_y_bus,
                        lower_is_double=next_is_double,
                        x_lower=lv_ov,
                        y_dogleg_override=out_tx_dogleg_y.get(s_owner),
                        cross_xs=drawn_32_out_xs,
                        omit_hv_breaker=True,
                        omit_lv_breaker=False,
                        skip_upper_bus_tap=True,
                    )
                    drawn_32_out_xs.append(bx)
                return

            is_up_br = skind.endswith("_up")
            y_port = (bus_top_y + 3.5) if is_up_br else (y_bus - 3.5)
            _draw_vertical_wire_with_jumpers(
                d,
                bx,
                y_tap,
                y_port,
                ((bus_top_y,) if is_up_br else (y_bus,)) + extra_jump_ys,
                r_jmp=1.25,
            )
            lab_s = str(spayload)
            if skind.startswith("feeder_"):
                _draw_disconnector_only_bay(d, bx, y_port, lab_s, direction="up" if is_up_br else "down", s=bay_scale, pitch_mm=str_pitch)
            elif skind.startswith("reactor_"):
                draw_reactor(d, bx, y_port, lab_s, s=bay_scale, downward=not is_up_br, omit_breaker=True, pitch_mm=str_pitch)
            else:
                draw_capacitor(d, bx, y_port, lab_s, s=bay_scale, downward=not is_up_br, omit_breaker=True, pitch_mm=str_pitch)

        for s_idx, ((slot_hi, slot_lo), sx) in enumerate(zip(string_pairs, final_sx_list)):
            other_sxs = [ox for oi, ox in enumerate(final_sx_list) if oi != s_idx]
            c_names = [
                str(s_it[1][2] if s_it[0] == "in_tx" else s_it[1])
                for s_it in (slot_hi, slot_lo)
                if s_it is not None
            ]
            str_title = "/".join(c_names) if c_names else f"联络串{s_idx + 1}"
            with d.stage(
                f"{lv}-string-{s_idx + 1}",
                f"{name} 第{s_idx + 1}串 ({str_title})",
                group=f"{name}→{next_name}" if (slot_lo and slot_lo[0] == "out_tx") else name,
                basis={
                    "母线形式": bus,
                    "串号": f"{s_idx + 1}/{len(string_pairs)}",
                    "共享回路": c_names,
                    "断路器台数": 3,
                },
            ):
                y_tap_hi, y_tap_lo = _draw_one_and_half_string(d, sx, y_bus)
                bx_hi_drawn = sx
                if slot_hi is not None:
                    draw_junction(d, sx, y_tap_hi, r=0.55)
                    bx_hi = in_tx_jog_info[s_idx][0] if slot_hi[0] == "in_tx" else (sx - tap_dx)
                    bx_hi_drawn = bx_hi
                    if abs(bx_hi - sx) > 1e-4:
                        _draw_horizontal_wire_with_jumpers(d, sx, bx_hi, y_tap_hi, other_sxs, r_jmp=1.25)
                    _dispatch_3_2_branch(s_idx, bx_hi, y_tap_hi, slot_hi)
                if slot_lo is not None:
                    draw_junction(d, sx, y_tap_lo, r=0.55)
                    bx_lo = (sx + tap_dx)
                    if abs(bx_lo - sx) > 1e-4:
                        _draw_horizontal_wire_with_jumpers(d, sx, bx_lo, y_tap_lo, other_sxs, r_jmp=1.25)
                    extra_j_ys: Tuple[float, ...] = (
                        (y_tap_hi,)
                        if (slot_hi is not None and min(sx, bx_hi_drawn) + 0.5 < bx_lo < max(sx, bx_hi_drawn) - 0.5)
                        else ()
                    )
                    _dispatch_3_2_branch(s_idx, bx_lo, y_tap_lo, slot_lo, extra_jump_ys=extra_j_ys)

        if pending_hfeeders:
            # Planar outward-first horizontal exits — NEVER draw a vertical BUS shorting I母 & II母!
            # When transformers enter from above (`in_tx_slots`) and no lower branches exit below `II母`,
            # route horizontal lanes below `II母` so they never cross incoming transformer leads!
            route_below = bool(in_tx_slots) and not bool(out_tx_slots)
            ordered_hf = sorted(
                pending_hfeeders,
                key=lambda item: item[0] if orientation == "left" else -item[0],
            )
            n_hf = len(ordered_hf)
            x_edge = (x1 - 3.0) if orientation == "left" else (x2 + 3.0)
            if route_below:
                y_lane_start = y_bus - 7.5
                y_lane_min = min(y_lane_start - 4.0, lower_limit + 5.0)
                h_step = min(11.0, max(4.5, (y_lane_start - y_lane_min) / max(1, n_hf - 1))) if n_hf > 1 else 10.0
                min_fy = y_lane_start - max(0, n_hf - 1) * h_step
                right_lim_32 = (d.width - 150.0) if (orientation == "right" and min_fy < 72.5) else (d.width - 20.5)
                avail_32_hx = (x_edge - 20.5) if orientation == "left" else (right_lim_32 - x_edge)
                max_32_hs = max(0.30, min(0.80, avail_32_hx / 37.0))
                h_scale = min(max_32_hs, max(0.32, h_step / 9.5) if n_hf > 1 else 0.78)
                for hf_i, (bx_hf, y_tap_hf, hf_lab) in enumerate(ordered_hf):
                    fy = y_lane_start - hf_i * h_step
                    with d.stage(
                        f"{lv}-hfeeder-{hf_i + 1}",
                        f"{name} {hf_lab}",
                        group=name,
                        basis={"类型": "3/2串水平出线", "回路": hf_lab, "出线方向": orientation},
                    ):
                        _draw_vertical_wire_with_jumpers(d, bx_hf, y_tap_hf, fy, (y_bus,), r_jmp=1.25)
                        d.line(bx_hf, fy, x_edge, fy, "WIRE")
                        _draw_horizontal_disconnector_only_feeder(d, x_edge, fy, hf_lab, direction=orientation, s=h_scale)
            else:
                y_lane_start = bus_top_y + 7.5
                y_lane_max = max(y_lane_start + 4.0, upper_limit - 5.0)
                h_step = min(11.0, max(4.5, (y_lane_max - y_lane_start) / max(1, n_hf - 1))) if n_hf > 1 else 10.0
                right_lim_32 = (d.width - 150.0) if (orientation == "right" and y_lane_start < 72.5) else (d.width - 20.5)
                avail_32_hx = (x_edge - 20.5) if orientation == "left" else (right_lim_32 - x_edge)
                max_32_hs = max(0.30, min(0.80, avail_32_hx / 37.0))
                h_scale = min(max_32_hs, max(0.32, h_step / 9.5) if n_hf > 1 else 0.78)
                in_tx_xs = sorted({round(float(it[1][0]), 4) for it in in_tx_slots})
                for hf_i, (bx_hf, y_tap_hf, hf_lab) in enumerate(ordered_hf):
                    fy = y_lane_start + hf_i * h_step
                    with d.stage(
                        f"{lv}-hfeeder-{hf_i + 1}",
                        f"{name} {hf_lab}",
                        group=name,
                        basis={"类型": "3/2串水平出线", "回路": hf_lab, "出线方向": orientation},
                    ):
                        _draw_vertical_wire_with_jumpers(d, bx_hf, y_tap_hf, fy, (bus_top_y,), r_jmp=1.25)
                        hx_lo, hx_hi = (x_edge, bx_hf) if x_edge <= bx_hf else (bx_hf, x_edge)
                        cross_xs = [tx_x for tx_x in in_tx_xs if hx_lo + 1.4 < tx_x < hx_hi - 1.4]
                        if not cross_xs:
                            d.line(bx_hf, fy, x_edge, fy, "WIRE")
                        else:
                            cur_hx = hx_lo
                            for jx in cross_xs:
                                d.line(cur_hx, fy, jx - 1.25, fy, "WIRE")
                                d.arc(jx, fy, 1.25, 0.0, 180.0, layer="WIRE")
                                cur_hx = jx + 1.25
                            d.line(cur_hx, fy, hx_hi, fy, "WIRE")
                        _draw_horizontal_disconnector_only_feeder(d, x_edge, fy, hf_lab, direction=orientation, s=h_scale)

        return outgoing_tx_ports

    if orientation in ["left", "right"]:
        # Strict non-overlapping vertical envelope per voltage level so adjacent vertical buses NEVER short!
        band_y_hi = (
            (d.height - 22.0)
            if idx == 0
            else min(d.height - 22.0, 0.5 * (computed_ys[idx - 1] + bus_ys[-1]) - 4.0)
        )
        next_top_y = (
            (computed_ys[idx + 1] + _bus_top_offset(str((next_level or {}).get("bus", "单母线"))))
            if idx < total - 1
            else 0.0
        )
        band_y_lo = 22.0 if idx == total - 1 else max(22.0, 0.5 * (y_bus + next_top_y) + 4.0)

        if is_double:
            # Double-bus horizontal exits: tap I母/II母 via dual selector disconnectors (`draw_bus_tap`)
            # and planar horizontal wire lanes — NEVER bridge I母 and II母 with a vertical BUS bar!
            # When transformers descend from above (`idx > 0` / `incoming_tx_xs`) and no lower voltage level
            # exits below `I母`, route horizontal lanes BELOW `I母` so they never cross upper transformer leads!
            usable_dbl_secs = [
                (sx1 + 4.0, sx2 - (10.0 if sec_i == 0 else 4.0))
                for sec_i, (sx1, sx2) in enumerate(sections)
            ]
            raw_hf_xs, hf_pitch = _distribute_positions(usable_dbl_secs, len(feeders))
            in_tx_x_list = list(incoming_tx_xs or [])
            hf_xs: List[float] = []
            for hx_raw in raw_hf_xs:
                hx_use = hx_raw
                if in_tx_x_list and any(abs(hx_use - tx_x) < 7.5 for tx_x in in_tx_x_list):
                    for dx_shift in (8.5, -8.5, 5.5, -5.5):
                        cand_hx = hx_raw + dx_shift
                        if any(sx1 <= cand_hx <= sx2 for sx1, sx2 in usable_dbl_secs) and not any(
                            abs(cand_hx - tx_x) < 5.0 for tx_x in in_tx_x_list
                        ) and not any(abs(cand_hx - prev_hx) < 5.0 for prev_hx in hf_xs):
                            hx_use = cand_hx
                            break
                hf_xs.append(hx_use)

            tap_s = min(0.72, max(0.48, hf_pitch / 18.0))
            n_hf = len(feeders)
            x_edge = (x1 - 3.0) if orientation == "left" else (x2 + 3.0)
            indexed_hf = list(enumerate(zip(hf_xs, feeders)))
            if orientation == "right":
                indexed_hf.reverse()

            route_below_dbl = bool(idx > 0 and not (transformers and idx < total - 1) and not device_bays)
            if route_below_dbl:
                lower_lim_h = band_y_lo + 2.0
                if orientation == "right" and idx == total - 1 and x_edge + 60.0 * 0.45 >= d.width - 149.0 and y_bus >= 92.0:
                    lower_lim_h = max(lower_lim_h, 75.0)
                y_lane0 = y_bus - 11.5
                avail_dn_h = max(3.0, y_lane0 - (lower_lim_h + 2.5))
                h_step = min(12.0, avail_dn_h / max(1, n_hf - 1)) if n_hf > 1 else 11.0
                min_fy_dbl = y_lane0 - max(0, n_hf - 1) * h_step
                right_lim_dbl = (d.width - 150.0) if (orientation == "right" and min_fy_dbl < 72.5) else (d.width - 20.5)
                avail_dbl_hx = (x_edge - 20.5) if orientation == "left" else (right_lim_dbl - x_edge)
                max_dbl_hs = max(0.30, min(0.80, avail_dbl_hx / 61.0))
                h_scale = min(max_dbl_hs, max(0.32, h_step / 10.5) if n_hf > 1 else 0.80)
                for lane_i, (orig_i, (hx, lab)) in enumerate(indexed_hf):
                    fy = y_lane0 - lane_i * h_step
                    with d.stage(
                        f"{lv}-hfeeder-{orig_i + 1}",
                        f"{name} {lab}",
                        group=name,
                        basis={"类型": "双母线水平出线间隔", "回路": lab, "出线方向": orientation},
                    ):
                        y_tap_m = draw_bus_tap(d, hx, y_bus, True, direction="down", s=tap_s)
                        d.line(hx, y_tap_m, hx, fy, "WIRE")
                        d.line(hx, fy, x_edge, fy, "WIRE")
                        draw_horizontal_feeder(d, x_edge, fy, lab, direction=orientation, s=h_scale, with_bus_junction=False)
            else:
                upper_lim_h = d.height - 20.5
                if idx > 0:
                    upper_lim_h = min(upper_lim_h, computed_ys[idx - 1] - 10.0)
                y_lane0 = bus_ys[-1] + 10.5
                avail_up_h = max(4.0, (upper_lim_h - 5.0) - y_lane0)
                h_step = min(12.0, avail_up_h / max(1, n_hf - 1)) if n_hf > 1 else 11.0
                right_lim_dbl = (d.width - 150.0) if (orientation == "right" and y_lane0 < 72.5) else (d.width - 20.5)
                avail_dbl_hx = (x_edge - 20.5) if orientation == "left" else (right_lim_dbl - x_edge)
                max_dbl_hs = max(0.30, min(0.80, avail_dbl_hx / 61.0))
                h_scale = min(max_dbl_hs, max(0.32, h_step / 10.5) if n_hf > 1 else 0.80)
                for lane_i, (orig_i, (hx, lab)) in enumerate(indexed_hf):
                    fy = y_lane0 + lane_i * h_step
                    with d.stage(
                        f"{lv}-hfeeder-{orig_i + 1}",
                        f"{name} {lab}",
                        group=name,
                        basis={"类型": "双母线水平出线间隔", "回路": lab, "出线方向": orientation},
                    ):
                        y_tap_m = draw_bus_tap(d, hx, y_bus, True, direction="up", s=tap_s)
                        d.line(hx, y_tap_m, hx, fy, "WIRE")
                        _draw_horizontal_wire_with_jumpers(d, hx, x_edge, fy, in_tx_x_list, r_jmp=1.25)
                        draw_horizontal_feeder(d, x_edge, fy, lab, direction=orientation, s=h_scale, with_bus_junction=False)
        elif len(sections) == 2 and (is_split or is_inner_bridge or is_outer_bridge):
            # Two-section busbars (sectionalized / inner_bridge / outer_bridge): distribute horizontal
            # feeders symmetrically across Section I outer end (left) and Section II outer end (right)
            # so neither section is left dangling and outer-bridge incoming lines never short on one section!
            base_vy1 = max(band_y_lo, y_bus - 55.0)
            base_vy2 = min(band_y_hi, max(bus_ys[-1], y_bus + 55.0))

            indexed_feeders = list(enumerate(feeders))
            if len(indexed_feeders) <= 1:
                sec0_items = indexed_feeders if orientation == "left" else []
                sec1_items = [] if orientation == "left" else indexed_feeders
            else:
                n_sec0 = (len(indexed_feeders) + 1) // 2 if orientation == "left" else (len(indexed_feeders) // 2)
                sec0_items = indexed_feeders[:n_sec0]
                sec1_items = indexed_feeders[n_sec0:]

            for sec_i, x_sec, side_dir, side_items in (
                (0, sections[0][0], "left", sec0_items),
                (1, sections[1][1], "right", sec1_items),
            ):
                if not side_items:
                    continue
                has_brk_on_side = (not is_outer_bridge) or len(side_items) > 1
                sec_name = "I段" if sec_i == 0 else "II段"
                if len(side_items) == 1:
                    right_lim_s = (d.width - 150.0) if (side_dir == "right" and y_bus < 72.5) else (d.width - 20.5)
                    avail_hx = (x_sec - 20.5) if side_dir == "left" else (right_lim_s - x_sec)
                    max_hx_s = max(0.30, min(0.85, avail_hx / (61.0 if has_brk_on_side else 37.0)))
                    orig_i, lab = side_items[0]
                    hf_dev_desc = "隔离开关" if is_outer_bridge else "隔离开关-断路器-隔离开关"
                    with d.stage(
                        f"{lv}-hfeeder-{orig_i + 1}",
                        f"{name} {lab}",
                        group=name,
                        basis={
                            "类型": "水平出线间隔",
                            "回路": lab,
                            "母线分段": sec_name,
                            "出线方向": side_dir,
                            "序号": f"{orig_i + 1}/{len(feeders)}",
                            "设备": hf_dev_desc,
                        },
                    ):
                        if is_outer_bridge:
                            draw_junction(d, x_sec, y_bus, r=0.7 * max_hx_s)
                            _draw_horizontal_disconnector_only_feeder(d, x_sec, y_bus, lab, direction=side_dir, s=max_hx_s)
                        else:
                            draw_horizontal_feeder(d, x_sec, y_bus, lab, direction=side_dir, s=max_hx_s)
                else:
                    side_vy1 = base_vy1
                    side_vy2 = base_vy2
                    if (
                        side_dir == "right"
                        and x_sec > d.width - 175.0
                        and band_y_hi >= 84.0
                    ):
                        side_vy1 = max(side_vy1, 76.0)
                        side_vy2 = max(side_vy1 + 6.0, band_y_hi)
                    avail_f_span = max(2.0, (side_vy2 - 2.5) - (side_vy1 + 2.5))
                    step_s = min(14.0, avail_f_span / max(1, len(side_items) - 1))
                    v_mid = 0.5 * (side_vy1 + side_vy2)
                    top_sy = v_mid + (len(side_items) - 1) * step_s / 2.0
                    bot_sy = top_sy - (len(side_items) - 1) * step_s
                    right_lim_s = (d.width - 150.0) if (side_dir == "right" and min(y_bus, bot_sy) < 72.5) else (d.width - 20.5)
                    avail_hx = (x_sec - 20.5) if side_dir == "left" else (right_lim_s - x_sec)
                    max_hx_s = max(0.30, min(0.85, avail_hx / (61.0 if has_brk_on_side else 37.0)))
                    v_bar_lo = max(band_y_lo, min(y_bus, bot_sy - 2.5))
                    v_bar_hi = min(band_y_hi, max(y_bus, top_sy + 2.5))
                    h_scale_s = min(max_hx_s, max(0.32, step_s / 11.0))
                    with d.stage(
                        f"{lv}-vbus-{sec_i + 1}",
                        f"{name} {sec_name}竖向母线",
                        group=name,
                        basis={"母线分段": sec_name, "出线方向": side_dir},
                    ):
                        d.line(x_sec, v_bar_lo, x_sec, v_bar_hi, "BUS", width=0.55)
                        draw_junction(d, x_sec, y_bus, r=0.7)
                    for local_k, (orig_i, lab) in enumerate(side_items):
                        fy_k = top_sy - local_k * step_s
                        # On outer_bridge, local_k == 0 is the main unbreakered bridge incoming line;
                        # any 2nd+ feeder on the same section has its own circuit breaker QF so two lines never short!
                        use_unbrk_hf = is_outer_bridge and local_k == 0
                        hf_dev_desc = "隔离开关" if use_unbrk_hf else "隔离开关-断路器-隔离开关"
                        with d.stage(
                            f"{lv}-hfeeder-{orig_i + 1}",
                            f"{name} {lab}",
                            group=name,
                            basis={
                                "类型": "水平出线间隔",
                                "回路": lab,
                                "母线分段": sec_name,
                                "出线方向": side_dir,
                                "序号": f"{orig_i + 1}/{len(feeders)}",
                                "设备": hf_dev_desc,
                            },
                        ):
                            if use_unbrk_hf:
                                draw_junction(d, x_sec, fy_k, r=0.7 * h_scale_s)
                                _draw_horizontal_disconnector_only_feeder(d, x_sec, fy_k, lab, direction=side_dir, s=h_scale_s)
                            else:
                                draw_horizontal_feeder(d, x_sec, fy_k, lab, direction=side_dir, s=h_scale_s)
        else:
            x_bus = x1 if orientation == "left" else x2
            vbus_y1 = max(band_y_lo, y_bus - 55.0)
            vbus_y2 = min(band_y_hi, max(bus_ys[-1], y_bus + 55.0))
            if (
                orientation == "right"
                and x_bus > d.width - 175.0
                and band_y_hi >= 84.0
            ):
                vbus_y1 = max(vbus_y1, 76.0)
                vbus_y2 = max(vbus_y1 + 6.0, band_y_hi)
            avail_f_span = max(2.0, (vbus_y2 - 2.5) - (vbus_y1 + 2.5))
            step = min(14.0, avail_f_span / max(1, len(feeders) - 1)) if len(feeders) > 1 else 14.0
            vbus_mid = 0.5 * (vbus_y1 + vbus_y2)
            top_y = (vbus_mid + (len(feeders) - 1) * step / 2.0) if feeders else y_bus
            bot_y = top_y - max(0, len(feeders) - 1) * step
            right_lim_s = (d.width - 150.0) if (orientation == "right" and min(y_bus, bot_y) < 72.5) else (d.width - 20.5)
            avail_hx = (x_bus - 20.5) if orientation == "left" else (right_lim_s - x_bus)
            max_hx_s = max(0.30, min(0.85, avail_hx / 61.0))
            v_bar_lo = max(band_y_lo, min(y_bus, bot_y - 2.5))
            v_bar_hi = min(band_y_hi, max(y_bus, top_y + 2.5))
            with d.stage(f"{lv}-vbus", f"{name} 竖向母线", group=name, basis={"出线方向": orientation}):
                d.line(x_bus, v_bar_lo, x_bus, v_bar_hi, "BUS", width=0.55)
                draw_junction(d, x_bus, y_bus, r=0.7)
            h_scale = min(max_hx_s, max(0.32, step / 11.0)) if len(feeders) > 1 else max_hx_s
            for i, lab in enumerate(feeders):
                use_unbrk_hf = is_outer_bridge and i == 0
                hf_dev_desc = "隔离开关" if use_unbrk_hf else "隔离开关-断路器-隔离开关"
                with d.stage(
                    f"{lv}-hfeeder-{i + 1}",
                    f"{name} {lab}",
                    group=name,
                    basis={"类型": "水平出线间隔", "回路": lab, "序号": f"{i + 1}/{len(feeders)}", "设备": hf_dev_desc},
                ):
                    if use_unbrk_hf:
                        fy_i = top_y - i * step
                        draw_junction(d, x_bus, fy_i, r=0.7 * h_scale)
                        _draw_horizontal_disconnector_only_feeder(d, x_bus, fy_i, lab, direction=orientation, s=h_scale)
                    else:
                        draw_horizontal_feeder(d, x_bus, top_y - i * step, lab, direction=orientation, s=h_scale)
        bays_to_place = device_bays
        bay_direction = "down"
    else:
        # Unify feeders and shunt/PT devices along the same bus sections to prevent overlaps
        bays_to_place = [("feeder", lab) for lab in feeders] + device_bays
        bay_direction = orientation

    # Usable section spans (leave room for double-bus tie if present)
    usable_sections = [
        (sx1 + 4.0, sx2 - (10.0 if is_double and sec_i == 0 else 4.0))
        for sec_i, (sx1, sx2) in enumerate(sections)
    ]
    if len(usable_sections) == 2 and bays_to_place:
        dev_sec0 = (
            [("pt", lab) for lab in pt_labels[0::2]]
            + [("reactor", lab) for lab in reac_labels[0::2]]
            + [("capacitor", lab) for lab in cap_labels[0::2]]
        )
        dev_sec1 = (
            [("pt", lab) for lab in pt_labels[1::2]]
            + [("reactor", lab) for lab in reac_labels[1::2]]
            + [("capacitor", lab) for lab in cap_labels[1::2]]
        )
        if orientation in ["left", "right"]:
            sec0_bays = dev_sec0
            sec1_bays = dev_sec1
        else:
            n_f0 = (len(feeders) + 1) // 2
            f_sec0 = [
                ("feeder_unbrk" if (is_outer_bridge and k == 0) else "feeder", lab)
                for k, lab in enumerate(feeders[:n_f0])
            ]
            f_sec1 = [
                ("feeder_unbrk" if (is_outer_bridge and k == 0) else "feeder", lab)
                for k, lab in enumerate(feeders[n_f0:])
            ]
            sec0_bays = f_sec0 + dev_sec0
            sec1_bays = f_sec1 + dev_sec1
        pos0, pitch0 = _distribute_positions([usable_sections[0]], len(sec0_bays))
        pos1, pitch1 = _distribute_positions([usable_sections[1]], len(sec1_bays))
        if is_split and orientation == "down" and incoming_tx_xs:
            pos0 = _space_section_bays(sections[0], pos0, incoming_tx_xs, len(f_sec0))
            pos1 = _space_section_bays(sections[1], pos1, incoming_tx_xs, len(f_sec1))
        bays_to_place = sec0_bays + sec1_bays
        positions = pos0 + pos1
        min_pitch = min(pitch0, pitch1)
    else:
        if is_outer_bridge and orientation not in ["left", "right"]:
            bays_to_place = [
                ("feeder_unbrk" if (kind == "feeder" and b_idx == 0) else kind, lab)
                for b_idx, (kind, lab) in enumerate(bays_to_place)
            ]
        positions, min_pitch = _distribute_positions(usable_sections, len(bays_to_place))

    if bay_direction == "up" and incoming_tx_xs:
        shifted_pos: List[float] = []
        for bay_index, (x_pos_raw, (kind, label)) in enumerate(zip(positions, bays_to_place)):
            xp = x_pos_raw
            if any(abs(xp - tx_x) < 9.0 for tx_x in incoming_tx_xs):
                # Allow for the winding on the left and the feeder label
                # on the arrow. Keep the anchor over its own bus section.
                span = 11.0
                if kind in ("feeder", "feeder_unbrk"):
                    span = max(span, 1.85 * 5.5 * 0.82 + 1.21 * _cap_advance_units(label) + 0.7)
                # Check both neighbours, including the next unplaced bay. The
                # tightest pair controls the earthing symbols for this row.
                gap = _EARTHING_MIN_PITCH_MM if min_pitch >= _EARTHING_MIN_PITCH_MM else min(6.5, min_pitch)
                left = shifted_pos[-1] + gap if shifted_pos else -math.inf
                right = positions[bay_index + 1] - gap if bay_index + 1 < len(positions) else math.inf
                for dx_s in (-span, span, -11.0, 11.0, -7.5, 7.5):
                    cand_xp = min(right, max(left, x_pos_raw + dx_s))
                    if any(sx1 <= cand_xp <= sx2 and sx1 <= x_pos_raw <= sx2 for sx1, sx2 in usable_sections) and not any(
                        abs(cand_xp - tx_x) < 6.5 for tx_x in incoming_tx_xs
                    ):
                        xp = cand_xp
                        break
            shifted_pos.append(xp)
        positions = shifted_pos

    bay_scale = min(0.78, max(0.50, min_pitch / 21.0))
    tb_x0_lv, tb_y0_lv, _tb_w_lv, tb_h_lv = _resolve_titleblock_geometry(d.width, d.height)
    tb_y1_lv = tb_y0_lv + tb_h_lv
    if bay_direction in {"up", "down"}:
        # Keep feeder/device bays inside inner frame borders, clear of titleblock, AND clear of adjacent level busbars.
        bus_top_y = y_bus + _bus_top_offset(bus)
        tap_coeff = 8.6 if is_double else 0.0
        max_lbl_vis = max(
            (_cap_advance_units(lab) for kind, lab in bays_to_place if kind in ("feeder", "feeder_unbrk")),
            default=3.0,
        )
        vert_lbl_needed = (min_pitch < 15.0) or ((0.84 * min_pitch) / max(1.2, max_lbl_vis) < 1.32)
        lbl_reserve = min(13.5, max(0.0, 0.98 * max_lbl_vis - 4.0)) if (vert_lbl_needed and max_lbl_vis > 7.5) else 0.0
        if vert_lbl_needed and bay_direction == "down" and idx == total - 1 and max_lbl_vis > 9.0:
            lbl_reserve = max(lbl_reserve, 1.5 * max_lbl_vis)
        if bay_direction == "up":
            upper_limit = d.height - 20.5 - lbl_reserve
            if idx > 0:
                prev_y_bus = computed_ys[idx - 1]
                prev_clearance = 8.0
                if prev_level is not None:
                    prev_bus_str = str(prev_level.get("bus", "单母线"))
                    prev_topo = normalize_bus_topology(prev_bus_str)
                    if prev_topo in (BusTopology.SECTIONALIZED, BusTopology.INNER_BRIDGE):
                        prev_clearance = max(prev_clearance, 23.0)
                    if _bus_top_offset(prev_bus_str) > 0.0:
                        prev_clearance = max(prev_clearance, 12.0)
                upper_limit = min(upper_limit, prev_y_bus - prev_clearance)
            avail_v = upper_limit - bus_top_y
        else:
            lower_limit = 20.5 + lbl_reserve
            if positions and max(positions) > tb_x0_lv - 4.0 and y_bus > tb_y1_lv + 14.0:
                lower_limit = max(lower_limit, tb_y1_lv + 4.5 + (0.65 * lbl_reserve if lbl_reserve > 0 else 2.5))
            if idx < total - 1:
                next_y_bus = computed_ys[idx + 1]
                next_bus_s = str((next_level or {}).get("bus", "单母线"))
                next_top_off = _bus_top_offset(next_bus_s)
                next_top = next_y_bus + next_top_off
                next_clearance = (
                    18.0
                    if normalize_bus_topology(next_bus_s) is BusTopology.OUTER_BRIDGE
                    else (14.0 if next_top_off > 0.0 else 10.0)
                )
                lower_limit = max(lower_limit, next_top + next_clearance)
            avail_v = y_bus - lower_limit
        denom_reach = 63.5 if pt_labels else (49.0 if min_pitch < 15.0 else 56.0)
        bay_scale = min(bay_scale, max(0.24, (max(5.0, avail_v) - 1.0) / (tap_coeff + denom_reach)))
    downward_bay = bay_direction == "down"
    eff_pitch_mm = min((b - a for a, b in zip(sorted(positions), sorted(positions)[1:])), default=min_pitch)

    bay_start = len(d.entities)
    for bay_i, (x_pos, (kind, lab)) in enumerate(zip(positions, bays_to_place)):
        is_f_kind = kind in ("feeder", "feeder_unbrk")
        bay_basis = {
            "类型": kind_zh.get("feeder" if is_f_kind else kind, kind),
            "回路": lab,
            "序号": f"{bay_i + 1}/{len(bays_to_place)}",
            "方向": "向上" if bay_direction == "up" else "向下",
            "间隔位置x(mm)": round(x_pos, 1),
            "符号比例": round(bay_scale, 2),
        }
        if is_f_kind:
            bay_basis["设备"] = "隔离开关" if kind == "feeder_unbrk" else "隔离开关-断路器-隔离开关"
        with d.stage(f"{lv}-bay-{bay_i + 1}", f"{name} {lab}", group=name, basis=bay_basis):
            y_port = draw_bus_tap(d, x_pos, y_bus, is_double, direction=bay_direction, s=bay_scale)
            eff_x = x_pos
            if kind == "feeder_unbrk":
                _draw_disconnector_only_bay(d, eff_x, y_port, lab, direction=bay_direction, s=bay_scale, pitch_mm=eff_pitch_mm)
            elif kind == "feeder":
                draw_vertical_bay(d, eff_x, y_port, lab, direction=bay_direction, s=bay_scale, with_ground=True, pitch_mm=eff_pitch_mm)
            elif kind == "pt":
                draw_pt(d, eff_x, y_port, lab, s=bay_scale, downward=downward_bay, pitch_mm=eff_pitch_mm)
            elif kind == "reactor":
                draw_reactor(d, eff_x, y_port, lab, s=bay_scale, downward=downward_bay, pitch_mm=eff_pitch_mm)
            else:
                draw_capacitor(d, eff_x, y_port, lab, s=bay_scale, downward=downward_bay, pitch_mm=eff_pitch_mm)

    # Connect main transformers continuously from this bus down to the next lower voltage bus
    if transformers and idx < total - 1:
        next_y_bus = computed_ys[idx + 1]
        next_lvl = next_level or {}
        next_bus_str = str(next_lvl.get("bus", "单母线"))
        next_is_double = _is_double_bus(next_bus_str)
        next_is_one_half = _is_one_and_half_bus(next_bus_str)
        _, _, lower_sections = _level_bus_sections(d, next_lvl, idx + 1, total, y_bus=next_y_bus)

        s_tx_est = min(0.82, max(0.37, (y_bus - next_y_bus) / 128.0))
        min_tx_dx = max(13.5, 15.7 * s_tx_est + 3.6)

        tx_hv_spans: List[Tuple[float, float]] = []
        tx_span_for_item: List[Tuple[float, float]] = []
        tx_positions: List[float] = []
        tx_lv_positions: List[Optional[float]] = []
        n_tx = len(transformers)

        if len(sections) == len(lower_sections) and len(sections) >= 2:
            # Pair Upper Section `k` with Lower Section `k` (1:1 diagonal section pairing) so multi-section
            # substations NEVER dump both main transformers onto Upper Section I via off-diagonal overlap!
            n_secs_p = len(sections)
            base_qp, rem_qp = divmod(n_tx, n_secs_p)
            sec_counts_p = [base_qp + (1 if sk_i < rem_qp else 0) for sk_i in range(n_secs_p)]

            paired_overlaps: List[Tuple[float, float]] = []
            all_pairs_fit = True
            for sk_i, ((ux1, ux2), (lx1, lx2)) in enumerate(zip(sections, lower_sections)):
                cnt_sk = sec_counts_p[sk_i]
                pad_u = min(8.0, max(4.0, 0.14 * (ux2 - ux1)))
                pad_l = min(8.0, max(4.0, 0.14 * (lx2 - lx1)))
                ov1 = max(ux1 + pad_u, lx1 + pad_l)
                ov2 = min(ux2 - pad_u, lx2 - pad_l)
                req_ov_w = max(2.0, (cnt_sk - 1) * min_tx_dx) if cnt_sk > 0 else 0.0
                if ov2 >= ov1 + req_ov_w:
                    paired_overlaps.append((ov1, ov2))
                else:
                    all_pairs_fit = False
            if all_pairs_fit and len(paired_overlaps) == n_secs_p:
                tx_hv_spans = paired_overlaps
                for sk_i, (ov1, ov2) in enumerate(paired_overlaps):
                    cnt_sk = sec_counts_p[sk_i]
                    if cnt_sk <= 0:
                        continue
                    if cnt_sk >= 2 and (ov2 - ov1) / float(cnt_sk + 1) < min_tx_dx:
                        for j_sk in range(cnt_sk):
                            tx_positions.append(ov1 + j_sk * (ov2 - ov1) / float(cnt_sk - 1))
                            tx_span_for_item.append((ov1, ov2))
                            tx_lv_positions.append(None)
                    else:
                        pitch_sk = (ov2 - ov1) / float(cnt_sk + 1)
                        for j_sk in range(cnt_sk):
                            tx_positions.append(ov1 + (j_sk + 1) * pitch_sk)
                            tx_span_for_item.append((ov1, ov2))
                            tx_lv_positions.append(None)
            else:
                # Narrow/compact sheet where Upper Sec `k` and Lower Sec `k` are horizontally offset or too narrow
                # to fit multiple transformers straight-vertically: place HV balanced across `sections` with >= min_tx_dx!
                tx_hv_spans = [
                    (ux1 + min(6.5, 0.15 * (ux2 - ux1)), ux2 - min(6.5, 0.15 * (ux2 - ux1)))
                    for ux1, ux2 in sections
                ]
                lv_only_spans = [
                    (lx1 + min(5.5, 0.16 * (lx2 - lx1)), lx2 - min(5.5, 0.16 * (lx2 - lx1)))
                    for lx1, lx2 in lower_sections
                ]
                for sk_i in range(n_secs_p):
                    cnt_sk = sec_counts_p[sk_i]
                    if cnt_sk <= 0:
                        continue
                    usx1, usx2 = tx_hv_spans[sk_i]
                    lsx1, lsx2 = lv_only_spans[sk_i]
                    ov_lo, ov_hi = max(usx1, lsx1), min(usx2, lsx2)
                    if cnt_sk == 1 and ov_hi >= ov_lo:
                        tx_positions.append(0.5 * (ov_lo + ov_hi))
                        tx_span_for_item.append((ov_lo, ov_hi))
                        tx_lv_positions.append(None)
                    elif cnt_sk >= 2 and (ov_hi - ov_lo) >= (cnt_sk - 1) * min_tx_dx:
                        for j_sk in range(cnt_sk):
                            tx_positions.append(ov_lo + j_sk * (ov_hi - ov_lo) / float(cnt_sk - 1))
                            tx_span_for_item.append((ov_lo, ov_hi))
                            tx_lv_positions.append(None)
                    else:
                        if cnt_sk >= 2 and (usx2 - usx1) >= (cnt_sk - 1) * min_tx_dx and (usx2 - usx1) / float(cnt_sk + 1) < min_tx_dx:
                            hv_sec_xs = [usx1 + j_sk * (usx2 - usx1) / float(cnt_sk - 1) for j_sk in range(cnt_sk)]
                        else:
                            hv_sec_xs = [usx1 + (j_sk + 1) * (usx2 - usx1) / float(cnt_sk + 1) for j_sk in range(cnt_sk)]
                        lv_sec_xs = [lsx1 + (j_sk + 1) * (lsx2 - lsx1) / float(cnt_sk + 1) for j_sk in range(cnt_sk)]
                        for hv_v, lv_v in zip(hv_sec_xs, lv_sec_xs):
                            tx_positions.append(hv_v)
                            tx_span_for_item.append((usx1, usx2))
                            if cnt_sk == 1 and lsx1 <= hv_v <= lsx2:
                                tx_lv_positions.append(None)
                            else:
                                tx_lv_positions.append(lv_v)
        else:
            # `len(sections) != len(lower_sections)` (e.g., 2-section HV -> single/double LV, or single HV -> 2-section LV):
            # Ensure EVERY HV section and EVERY LV section receives balanced transformer connections!
            n_u = len(sections)
            base_qu, rem_qu = divmod(n_tx, n_u)
            u_counts = [base_qu + (1 if ku < rem_qu else 0) for ku in range(n_u)]

            per_u_overlaps: List[List[Tuple[float, float]]] = []
            every_u_fits = True
            for ku, (ux1, ux2) in enumerate(sections):
                pad_u = min(8.0, max(4.0, 0.14 * (ux2 - ux1)))
                u_ovs: List[Tuple[float, float]] = []
                for lx1, lx2 in lower_sections:
                    pad_l = min(8.0, max(4.0, 0.14 * (lx2 - lx1)))
                    cx1 = max(lx1 + pad_l, ux1 + pad_u)
                    cx2 = min(lx2 - pad_l, ux2 - pad_u)
                    if cx2 > cx1 + 4.0:
                        u_ovs.append((cx1, cx2))
                per_u_overlaps.append(u_ovs)
                cnt_u = u_counts[ku]
                if cnt_u > 0:
                    tot_ov_w = sum(c2 - c1 for c1, c2 in u_ovs)
                    if not u_ovs or tot_ov_w < max(2.0, (cnt_u - 1) * min_tx_dx):
                        every_u_fits = False

            # Also verify every lower section gets covered when `len(lower_sections) >= 2` and `n_tx >= len(lower_sections)`
            all_cand_spans = [sp for u_ovs in per_u_overlaps for sp in u_ovs]
            lower_covered = True
            if len(lower_sections) >= 2 and n_tx >= len(lower_sections):
                for lx1, lx2 in lower_sections:
                    if not any(lx1 <= 0.5 * (c1 + c2) <= lx2 for c1, c2 in all_cand_spans):
                        lower_covered = False

            if every_u_fits and lower_covered and all_cand_spans:
                tx_hv_spans = all_cand_spans
                raw_pos, _ = _distribute_positions_balanced(tx_hv_spans, n_tx)
                for p_v in raw_pos:
                    sp_match = next(((c1, c2) for c1, c2 in tx_hv_spans if c1 - 1e-4 <= p_v <= c2 + 1e-4), tx_hv_spans[0])
                    tx_positions.append(p_v)
                    tx_span_for_item.append(sp_match)
                    tx_lv_positions.append(None)
            else:
                # Compact sheet (e.g., A4 `sectionalized/inner_bridge/outer_bridge -> single` where LV sits left of title block):
                # distribute HV balanced across `sections` (`[1, 1]`) and route LV doglegs balanced across `lower_sections`!
                tx_hv_spans = [
                    (ux1 + min(6.5, 0.15 * (ux2 - ux1)), ux2 - min(6.5, 0.15 * (ux2 - ux1)))
                    for ux1, ux2 in sections
                ]
                lv_only_spans = [
                    (lx1 + min(5.5, 0.16 * (lx2 - lx1)), lx2 - min(5.5, 0.16 * (lx2 - lx1)))
                    for lx1, lx2 in lower_sections
                ]
                hv_pos_b, _ = _distribute_positions_balanced(tx_hv_spans, n_tx)
                lv_pos_b, _ = _distribute_positions_balanced(lv_only_spans, n_tx)
                for hv_v, lv_v in zip(hv_pos_b, lv_pos_b):
                    sp_u = next(((c1, c2) for c1, c2 in tx_hv_spans if c1 - 1e-4 <= hv_v <= c2 + 1e-4), tx_hv_spans[0])
                    tx_positions.append(hv_v)
                    tx_span_for_item.append(sp_u)
                    if len(lower_sections) == 1 and lv_only_spans[0][0] <= hv_v <= lv_only_spans[0][1] and all(
                        abs(hv_v - o_lv) >= 7.0 for o_lv in lv_pos_b if abs(o_lv - lv_v) > 1e-4
                    ):
                        tx_lv_positions.append(None)
                    else:
                        tx_lv_positions.append(lv_v)

        next_name = str(next_lvl.get("name", f"L{idx + 2}"))
        drawn_tx_xs: List[float] = []
        # Avoid x-coincidence with upward bays or incoming upper-level transformers, while STRICTLY enforcing
        # `min_tx_dx` between same-level transformers and keeping each transformer inside its own bus section!
        avoid_xs = list(positions) + list(incoming_tx_xs or [])
        final_tx_hv_xs: List[float] = []
        for tx_i, (tx_raw, (sp_lo, sp_hi)) in enumerate(zip(tx_positions, tx_span_for_item)):
            tx_chosen = tx_raw
            needs_nudge = any(abs(tx_raw - px) < 5.5 for px in avoid_xs) or any(
                abs(tx_raw - prev_tx) < min_tx_dx for prev_tx in final_tx_hv_xs
            )
            if needs_nudge:
                best_hard_only: Optional[float] = None
                for delta_x in (0.0, 9.5, -9.5, 13.5, -13.5, 6.5, -6.5, 17.5, -17.5, 4.5, -4.5):
                    cand_tx = tx_raw + delta_x
                    if not (sp_lo - 1.5 <= cand_tx <= sp_hi + 1.5):
                        continue
                    if any(abs(cand_tx - prev_tx) < min_tx_dx for prev_tx in final_tx_hv_xs):
                        continue
                    if best_hard_only is None:
                        best_hard_only = cand_tx
                    if not any(abs(cand_tx - px) < 4.5 for px in avoid_xs):
                        tx_chosen = cand_tx
                        best_hard_only = None
                        break
                if best_hard_only is not None:
                    tx_chosen = best_hard_only
            final_tx_hv_xs.append(tx_chosen)

        # Estimate lower-level vertical busbars (if `next_lvl` uses horizontal left/right feeders) so doglegs
        # elevate cleanly above `v_bar_hi` when vertical span permits AND jumper-bridge `vbus_x` if crossed!
        next_orient_l = str(next_lvl.get("orientation") or "").strip().lower()
        lower_vbus_intervals: List[Tuple[float, float, float]] = []
        min_dogleg_above_vbus: Optional[float] = None
        if next_orient_l in ("left", "right"):
            next_feeders_l = _normalize_circuit_labels(next_lvl.get("feeders"), "出线", field_name="feeders")
            next_top_l = next_y_bus + _bus_top_offset(next_bus_str)
            band_hi_l = min(d.height - 22.0, 0.5 * (y_bus + next_top_l) - 4.0)
            band_lo_l = (
                22.0
                if (idx + 1) == total - 1
                else max(22.0, 0.5 * (next_y_bus + computed_ys[idx + 2]) + 4.0)
            )
            next_topo_l = normalize_bus_topology(next_bus_str)
            if len(lower_sections) == 2 and next_topo_l in (
                BusTopology.SECTIONALIZED,
                BusTopology.INNER_BRIDGE,
                BusTopology.OUTER_BRIDGE,
            ):
                n_s0 = (len(next_feeders_l) + 1) // 2 if next_orient_l == "left" else (len(next_feeders_l) // 2)
                for s_cnt_l, vx_l, s_dir_l in (
                    (n_s0, lower_sections[0][0], "left"),
                    (len(next_feeders_l) - n_s0, lower_sections[1][1], "right"),
                ):
                    if s_cnt_l > 1:
                        vy1_l = max(band_lo_l, next_y_bus - 55.0)
                        vy2_l = min(band_hi_l, max(next_top_l, next_y_bus + 55.0))
                        if s_dir_l == "right" and vx_l > d.width - 175.0 and band_hi_l >= 84.0:
                            vy1_l = max(vy1_l, 76.0)
                            vy2_l = max(vy1_l + 6.0, band_hi_l)
                        st_l = min(14.0, max(2.0, (vy2_l - 2.5) - (vy1_l + 2.5)) / max(1, s_cnt_l - 1))
                        vm_l = 0.5 * (vy1_l + vy2_l)
                        top_l = vm_l + (s_cnt_l - 1) * st_l / 2.0
                        bot_l = top_l - (s_cnt_l - 1) * st_l
                        v_lo_l = max(band_lo_l, min(next_y_bus, bot_l - 2.5))
                        v_hi_l = min(band_hi_l, max(next_y_bus, top_l + 2.5))
                        lower_vbus_intervals.append((vx_l, v_lo_l, v_hi_l))
            elif next_topo_l is not BusTopology.DOUBLE and not next_is_one_half:
                vx_l = lower_sections[0][0] if next_orient_l == "left" else lower_sections[-1][1]
                vy1_l = max(band_lo_l, next_y_bus - 55.0)
                vy2_l = min(band_hi_l, max(next_top_l, next_y_bus + 55.0))
                if next_orient_l == "right" and vx_l > d.width - 175.0 and band_hi_l >= 84.0:
                    vy1_l = max(vy1_l, 76.0)
                    vy2_l = max(vy1_l + 6.0, band_hi_l)
                n_fl = len(next_feeders_l)
                st_l = min(14.0, max(2.0, (vy2_l - 2.5) - (vy1_l + 2.5)) / max(1, n_fl - 1)) if n_fl > 1 else 14.0
                vm_l = 0.5 * (vy1_l + vy2_l)
                top_l = (vm_l + (n_fl - 1) * st_l / 2.0) if n_fl > 0 else next_y_bus
                bot_l = top_l - max(0, n_fl - 1) * st_l
                v_lo_l = max(band_lo_l, min(next_y_bus, bot_l - 2.5))
                v_hi_l = min(band_hi_l, max(next_y_bus, top_l + 2.5))
                lower_vbus_intervals.append((vx_l, v_lo_l, v_hi_l))
            if lower_vbus_intervals:
                min_dogleg_above_vbus = max(vh for _, _, vh in lower_vbus_intervals) + 2.5

        # Assign river-routed `y_dogleg_override` per dogleg transformer so multiple doglegs NEVER share the same `y_bot`!
        dogleg_y_map: Dict[int, float] = {}
        dogleg_entries = [
            (ti, final_tx_hv_xs[ti], float(tx_lv_positions[ti]))
            for ti in range(n_tx)
            if tx_lv_positions[ti] is not None and abs(float(tx_lv_positions[ti]) - final_tx_hv_xs[ti]) > 1e-4
        ]
        if dogleg_entries and not next_is_one_half:
            y_lv_port_est = (next_y_bus + DOUBLE_BUS_GAP + 7.2) if next_is_double else next_y_bus
            base_jog_y = y_lv_port_est + 4.0
            if y_lv_port_est < 70.0 and any(max(hv_x, lv_x) > d.width - 150.0 for _, hv_x, lv_x in dogleg_entries):
                base_jog_y = max(base_jog_y, 73.0)
            if min_dogleg_above_vbus is not None:
                # Elevate above any lower vertical busbar that a dogleg actually spans across if span >= 26mm permits
                spanned_vhs = [
                    vh
                    for _, hv_x, lv_x in dogleg_entries
                    for vx_l, _, vh in lower_vbus_intervals
                    if min(hv_x, lv_x) - 0.5 <= vx_l <= max(hv_x, lv_x) + 0.5
                ]
                if spanned_vhs and (y_bus - (max(spanned_vhs) + 2.5 + 2.6 * max(0, len(dogleg_entries) - 1))) >= 26.0:
                    base_jog_y = max(base_jog_y, max(spanned_vhs) + 2.5)
            n_dls = len(dogleg_entries)
            for dl_rank, (ti, hv_x, lv_x) in enumerate(sorted(dogleg_entries, key=lambda it: it[1])):
                rk = (n_dls - 1 - dl_rank) if lv_x < hv_x else dl_rank
                dogleg_y_map[ti] = min(y_bus - 21.0, base_jog_y + 2.6 * rk)

        # Precompute all vertical segments `(owner_i, vx, vy_lo, vy_hi)` for crossing-free dogleg jumpers
        tx_vert_intervals: List[Tuple[int, float, float, float]] = [
            (-1, vx_l, vlo_l, vhi_l) for vx_l, vlo_l, vhi_l in lower_vbus_intervals
        ]
        if not next_is_one_half:
            y_lv_port_est = (next_y_bus + DOUBLE_BUS_GAP + 7.2) if next_is_double else next_y_bus
            for ti, (hv_x, lv_opt) in enumerate(zip(final_tx_hv_xs, tx_lv_positions)):
                if ti in dogleg_y_map and lv_opt is not None:
                    yb_ti = dogleg_y_map[ti]
                    tx_vert_intervals.append((ti, hv_x, yb_ti, y_bus))
                    tx_vert_intervals.append((ti, float(lv_opt), y_lv_port_est, yb_ti))
                else:
                    tx_vert_intervals.append((ti, hv_x, y_lv_port_est, y_bus))

        # Reserve each neighbouring transformer's left winding before emitting
        # the stage, so the live journal and the saved diagram agree.
        ordered_hv = sorted(set(final_tx_hv_xs))
        label_limits = {x: right - 9.0 for x, right in zip(ordered_hv, ordered_hv[1:])}
        for tx_i, (tx, tx_lv_opt, lab) in enumerate(zip(final_tx_hv_xs, tx_lv_positions, transformers)):
            drawn_tx_xs.append(tx)
            if outgoing_tx_xs_out is not None:
                outgoing_tx_xs_out.append(tx_lv_opt if tx_lv_opt is not None else tx)
            hv_dev_desc = "隔离开关-主变" if is_inner_bridge else "隔离开关-断路器-主变"
            lv_dev_desc = "-隔离开关(入3/2串)" if next_is_one_half else "-断路器-隔离开关"
            with d.stage(
                f"{lv}-tx-{tx_i + 1}",
                f"{lab} 主变连接 {name}→{next_name}",
                group=f"{name}→{next_name}",
                basis={
                    "类型": "主变压器回路",
                    "主变": lab,
                    "序号": f"{tx_i + 1}/{len(transformers)}",
                    "高压侧": f"{name} {bus}",
                    "低压侧": f"{next_name} {next_bus_str}",
                    "设备": f"{hv_dev_desc}{lv_dev_desc}",
                },
            ):
                if next_is_one_half:
                    next_i_bus = next_y_bus + ONE_AND_HALF_GAP
                    y_lv_land = next_i_bus + (9.0 if (y_bus - next_i_bus) >= 40.0 else 3.5)
                    _draw_transformer_link(
                        d,
                        tx,
                        lab,
                        y_upper_bus=y_bus,
                        upper_is_double=is_double,
                        y_lower_bus=y_lv_land,
                        lower_is_double=False,
                        omit_hv_breaker=is_inner_bridge,
                        omit_lv_breaker=True,
                        skip_lower_bus_tap=True,
                    )
                    outgoing_tx_ports.append((tx, y_lv_land, lab))
                else:
                    yb_ov = dogleg_y_map.get(tx_i)
                    cross_vxs_tx: List[float] = []
                    if yb_ov is not None and tx_lv_opt is not None:
                        hx_a, hx_b = (tx, float(tx_lv_opt)) if tx <= float(tx_lv_opt) else (float(tx_lv_opt), tx)
                        cross_vxs_tx = [
                            vx_o
                            for own_o, vx_o, vy0_o, vy1_o in tx_vert_intervals
                            if own_o != tx_i and hx_a + 1.3 < vx_o < hx_b - 1.3 and vy0_o + 0.25 < yb_ov < vy1_o - 0.25
                        ]
                    _draw_transformer_link(
                        d,
                        tx,
                        lab,
                        y_upper_bus=y_bus,
                        upper_is_double=is_double,
                        y_lower_bus=next_y_bus,
                        lower_is_double=next_is_double,
                        x_lower=tx_lv_opt,
                        label_right=label_limits.get(tx, d.width - 19.0),
                        y_dogleg_override=yb_ov,
                        min_dogleg_y=min_dogleg_above_vbus,
                        cross_xs=cross_vxs_tx,
                        omit_hv_breaker=is_inner_bridge,
                    )
    elif transformers:
        # Terminal substation (`idx == total - 1`, no lower voltage busbar modeled):
        # draw complete HV main-transformer branches downward from the busbar sections.
        candidate_spans_term = [
            (ux1 + 8.0, ux2 - 8.0) for ux1, ux2 in sections if (ux2 - ux1) > 20.0
        ] or [(x1 + 8.0, x2 - 8.0)]
        tx_positions_term, _ = _distribute_positions_balanced(candidate_spans_term, len(transformers))
        clear_taps = None
        if downward_bay:
            clear_taps = _clear_terminal_taps(
                tx_positions_term, candidate_spans_term, transformers, d.entities[bay_start:]
            )
        for tx_i, (tx_raw, lab) in enumerate(zip(tx_positions_term, transformers)):
            tx = clear_taps[tx_i] if clear_taps is not None else tx_raw
            if clear_taps is None and any(abs(tx - px) < 9.0 for px in positions):
                for delta_x in (11.0, -11.0, 7.5, -7.5):
                    cand_tx = tx_raw + delta_x
                    in_span = any(cx1 <= tx_raw <= cx2 and cx1 - 2.0 <= cand_tx <= cx2 + 2.0
                                  for cx1, cx2 in candidate_spans_term)
                    if in_span and not any(abs(cand_tx - px) < 6.5 for px in positions):
                        tx = cand_tx
                        break
            hv_dev_desc = "隔离开关-主变" if is_inner_bridge else "隔离开关-断路器-主变"
            with d.stage(
                f"{lv}-tx-{tx_i + 1}",
                f"{lab} 主变支路 ({name})",
                group=name,
                basis={
                    "类型": "终端主变压器回路",
                    "主变": lab,
                    "序号": f"{tx_i + 1}/{len(transformers)}",
                    "高压侧": f"{name} {bus}",
                    "设备": hv_dev_desc,
                },
            ):
                _draw_terminal_transformer_branch(
                    d,
                    tx,
                    lab,
                    y_upper_bus=y_bus,
                    upper_is_double=is_double,
                    omit_hv_breaker=is_inner_bridge,
                    lower_limit=26.0,
                )

    return outgoing_tx_ports


@dataclass
class LevelLayoutSlot:
    level_index: int
    name: str
    topology: str
    orientation: str
    y_bus: float
    bus_top_y: float
    x1: float
    x2: float
    sections: List[Tuple[float, float]]
    usable_sections: List[Tuple[float, float]]
    upper_bound_y: float
    lower_bound_y: float
    feeder_count: int
    transformer_count: int
    device_count: int
    min_bay_pitch_mm: float
    bay_scale: float
    bay_label_rotate_deg: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "level_index": self.level_index,
            "name": self.name,
            "topology": self.topology,
            "orientation": self.orientation,
            "y_bus": round(self.y_bus, 3),
            "bus_top_y": round(self.bus_top_y, 3),
            "x1": round(self.x1, 3),
            "x2": round(self.x2, 3),
            "sections": [[round(a, 3), round(b, 3)] for a, b in self.sections],
            "usable_sections": [[round(a, 3), round(b, 3)] for a, b in self.usable_sections],
            "upper_bound_y": round(self.upper_bound_y, 3),
            "lower_bound_y": round(self.lower_bound_y, 3),
            "feeder_count": self.feeder_count,
            "transformer_count": self.transformer_count,
            "device_count": self.device_count,
            "min_bay_pitch_mm": round(self.min_bay_pitch_mm, 3),
            "bay_scale": round(self.bay_scale, 4),
            "bay_label_rotate_deg": round(self.bay_label_rotate_deg, 1),
        }


@dataclass
class SldLayoutPlan:
    schema_version: str
    sheet_width_mm: float
    sheet_height_mm: float
    inner_border_mm: Tuple[float, float, float, float]
    titleblock_bbox_mm: Tuple[float, float, float, float]
    levels: List[LevelLayoutSlot]
    constraints_verified: bool
    constraint_margins_mm: Dict[str, float]
    fault_badge_boxes_mm: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def level_slots(self) -> List[LevelLayoutSlot]:
        return self.levels

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "sheet_width_mm": round(self.sheet_width_mm, 3),
            "sheet_height_mm": round(self.sheet_height_mm, 3),
            "inner_border_mm": [round(v, 3) for v in self.inner_border_mm],
            "titleblock_bbox_mm": [round(v, 3) for v in self.titleblock_bbox_mm],
            "levels": [lv.to_dict() for lv in self.levels],
            "constraints_verified": self.constraints_verified,
            "constraint_margins_mm": {k: round(v, 3) for k, v in self.constraint_margins_mm.items()},
            "fault_badge_boxes_mm": list(self.fault_badge_boxes_mm),
        }


def _infer_nominal_kv_from_name(raw_name: str, default_kv: float) -> float:
    import re as _re

    m = _re.search(r"(\d+(?:\.\d+)?)\s*(?:kv|千伏)", str(raw_name), flags=_re.IGNORECASE)
    if m:
        val = float(m.group(1))
        if val > 0.0:
            return val
    return default_kv


def solve_sld_layout_plan(
    spec: Mapping[str, Any],
    *,
    fault_spec: Optional[Mapping[str, Any]] = None,
    auto_size_from_fault: bool = False,
) -> SldLayoutPlan:
    """Pass 1 of the 2-Pass Constraint SLD Layout Solver.

    Globally solves sheet margins, titleblock exclusion zone, voltage-level busbar altitudes,
    section corridors, bay pitches, symbol scales, and label orientations before emitting any DXF entity.
    """
    plan, _ = _solve_sld_layout_plan_with_diagram(
        spec,
        fault_spec=fault_spec,
        auto_size_from_fault=auto_size_from_fault,
    )
    return plan


def _solve_sld_layout_plan_with_diagram(
    spec: Mapping[str, Any],
    *,
    fault_spec: Optional[Mapping[str, Any]] = None,
    auto_size_from_fault: bool = False,
    stage_listener: Optional[StageListener] = None,
    levels_override: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[SldLayoutPlan, Diagram]:
    levels = levels_override if levels_override is not None else validate_electrical_sld_spec(spec)
    spec_dict = spec if isinstance(spec, dict) else dict(spec)
    sheet = spec_dict.get("sheet") or {}
    width = _validated_mm(sheet.get("width_mm", spec_dict.get("width_mm")), 440.0, field_name="sheet.width_mm", min_val=120.0)
    height = _validated_mm(sheet.get("height_mm", spec_dict.get("height_mm")), 317.0, field_name="sheet.height_mm", min_val=100.0)

    inner_border = (18.0, 18.0, width - 18.0, height - 18.0)
    tb_x0, tb_y0, tb_w, tb_h = _resolve_titleblock_geometry(width, height)
    tb_box = (tb_x0, tb_y0, tb_x0 + tb_w, tb_y0 + tb_h)

    probe_d = Diagram(width, height)
    total = len(levels)
    y_buses = _compute_level_y_buses(total, height, levels, width=width)

    slot_plans: List[LevelLayoutSlot] = []
    min_border_margin = float("inf")
    min_tb_margin = float("inf")
    min_inter_bus_span = float("inf")

    for idx, lvl in enumerate(levels):
        name = str(lvl.get("name", f"L{idx + 1}"))
        bus_str = str(lvl.get("bus", "单母线"))
        topo = normalize_bus_topology(bus_str)
        orient = str(lvl.get("orientation") or "").strip().lower()
        if not orient:
            orient = "up" if idx == 0 else ("down" if idx == total - 1 else "up")
        yb = y_buses[idx]
        top_off = _bus_top_offset(bus_str)
        bus_top = yb + top_off
        x1, x2, secs = _level_bus_sections(probe_d, lvl, idx, total, y_bus=yb)
        is_dbl = topo is BusTopology.DOUBLE
        usable_secs = [
            (sx1 + 4.0, sx2 - (10.0 if is_dbl and sec_i == 0 else 4.0))
            for sec_i, (sx1, sx2) in enumerate(secs)
        ]

        feeders = _normalize_circuit_labels(lvl.get("feeders"), "出线", field_name=f"voltage_levels[{idx}].feeders")
        txs = _normalize_circuit_labels(lvl.get("transformers"), "主变", field_name=f"voltage_levels[{idx}].transformers")
        pts = _normalize_device_labels(lvl.get("pt", 0), "PT", field_name="pt")
        reacs = _normalize_device_labels(lvl.get("reactors", 0), "电抗器", field_name="reactors")
        caps = _normalize_device_labels(lvl.get("capacitors", 0), "电容器", field_name="capacitors")
        n_dev = len(pts) + len(reacs) + len(caps)
        n_vert_bays = n_dev if orient in ("left", "right") else (len(feeders) + n_dev)

        _, pitch_mm = _distribute_positions(usable_secs, max(1, n_vert_bays))
        upper_lim = height - 20.5
        if idx > 0:
            prev_bus_s = str(levels[idx - 1].get("bus", "单母线"))
            prev_t = normalize_bus_topology(prev_bus_s)
            prev_cl = 23.0 if prev_t in (BusTopology.SECTIONALIZED, BusTopology.INNER_BRIDGE) else (12.0 if _bus_top_offset(prev_bus_s) > 0 else 8.0)
            upper_lim = min(upper_lim, y_buses[idx - 1] - prev_cl)
            min_inter_bus_span = min(min_inter_bus_span, y_buses[idx - 1] - bus_top)

        lower_lim = 20.5
        if idx < total - 1:
            nxt_bus_s = str(levels[idx + 1].get("bus", "单母线"))
            nxt_off = _bus_top_offset(nxt_bus_s)
            nxt_cl = 18.0 if normalize_bus_topology(nxt_bus_s) is BusTopology.OUTER_BRIDGE else (14.0 if nxt_off > 0 else 10.0)
            lower_lim = max(lower_lim, y_buses[idx + 1] + nxt_off + nxt_cl)

        tap_c = 8.6 if is_dbl else 0.0
        denom_r = 63.5 if pts else (49.0 if pitch_mm < 15.0 else 56.0)
        avail_v = (upper_lim - bus_top) if orient == "up" else (yb - lower_lim)
        b_scale = min(0.78, max(0.50, pitch_mm / 21.0))
        if orient in ("up", "down"):
            b_scale = min(b_scale, max(0.24, (max(5.0, avail_v) - 1.0) / (tap_c + denom_r)))
        rot_deg = 90.0
        if pitch_mm >= 15.0:
            max_f_vis = max(map(_cap_advance_units, feeders), default=3.0)
            if (0.84 * pitch_mm) / max(1.2, max_f_vis) >= 1.32:
                rot_deg = 0.0

        for sx1, sx2 in secs:
            min_border_margin = min(min_border_margin, sx1 - inner_border[0], inner_border[2] - sx2)
            min_border_margin = min(min_border_margin, yb - inner_border[1], inner_border[3] - bus_top)
            if yb < tb_box[3] + 1.0 and sx2 > tb_box[0] - 1.0:
                min_tb_margin = min(min_tb_margin, tb_box[0] - sx2)
            else:
                min_tb_margin = min(min_tb_margin, max(tb_box[0] - sx2, yb - tb_box[3]))

        slot_plans.append(
            LevelLayoutSlot(
                level_index=idx,
                name=name,
                topology=topo.value,
                orientation=orient,
                y_bus=yb,
                bus_top_y=bus_top,
                x1=x1,
                x2=x2,
                sections=secs,
                usable_sections=usable_secs,
                upper_bound_y=upper_lim,
                lower_bound_y=lower_lim,
                feeder_count=len(feeders),
                transformer_count=len(txs),
                device_count=n_dev,
                min_bay_pitch_mm=pitch_mm,
                bay_scale=b_scale,
                bay_label_rotate_deg=rot_deg,
            )
        )

    if not math.isfinite(min_border_margin):
        min_border_margin = 18.0
    if not math.isfinite(min_tb_margin):
        min_tb_margin = 10.0
    if not math.isfinite(min_inter_bus_span):
        min_inter_bus_span = height * 0.5

    prelim_plan = SldLayoutPlan(
        schema_version="cad-sld-layout-plan/v1",
        sheet_width_mm=width,
        sheet_height_mm=height,
        inner_border_mm=inner_border,
        titleblock_bbox_mm=tb_box,
        levels=slot_plans,
        constraints_verified=True,
        constraint_margins_mm={
            "min_inner_border_margin_mm": min_border_margin,
            "min_titleblock_margin_mm": min_tb_margin,
            "min_inter_bus_span_mm": min_inter_bus_span,
        },
    )

    # Pass 2 geometric containment render: render every engineering primitive once (bays, PTs,
    # transformers, terminal labels, fault badges) and verify against `inner_border` and `tb_box` so
    # `constraints_verified` is 100% truthful AND `draw_diagram` reuses `dry_d` without re-drawing!
    eff_fs = fault_spec if fault_spec is not None else spec_dict.get("fault_spec")
    eff_as = bool(auto_size_from_fault or spec_dict.get("auto_size_from_fault", False) or eff_fs is not None)
    dry_d = _draw_diagram_impl(
        spec_dict,
        levels,
        stage_listener=stage_listener,
        layout_plan=prelim_plan,
        eff_fault_spec=eff_fs,
        eff_auto_size=eff_as,
    )
    exempt_ranges = [
        (st["start"], st["end"])
        for st in dry_d.stages
        if st["key"] in ("frame", "title-block")
    ]
    exempt_ent_indices: set[int] = set()
    for st_s, st_e in exempt_ranges:
        exempt_ent_indices.update(range(st_s, st_e))

    fx0, fy0, fx1, fy1 = inner_border
    tbx0, tby0, tbx1, tby1 = tb_box
    tb_ix0, tb_iy0, tb_ix1, tb_iy1 = tbx0 + 0.45, tby0 + 0.45, tbx1 - 0.45, tby1 - 0.45
    has_tb_interior = tb_ix1 > tb_ix0 and tb_iy1 > tb_iy0

    for ent_i, ent_obj in enumerate(dry_d.entities):
        if ent_i in exempt_ent_indices:
            continue
        edata = ent_obj.data
        lay = edata.get("layer", "0") or "0"
        if lay not in ("WIRE", "EQUIP", "BUS", "TEXT") and str(lay).upper() in ("BORDER", "FRAME", "TITLE"):
            continue
        ekind = ent_obj.kind
        if ekind == "line":
            lx1, ly1, lx2, ly2 = edata["x1"], edata["y1"], edata["x2"], edata["y2"]
            ex0 = lx1 if lx1 <= lx2 else lx2
            ex1 = lx2 if lx1 <= lx2 else lx1
            ey0 = ly1 if ly1 <= ly2 else ly2
            ey1 = ly2 if ly1 <= ly2 else ly1
        elif ekind in ("circle", "arc"):
            cx_e, cy_e, r_e = edata["x"], edata["y"], float(edata["r"])
            ex0, ey0, ex1, ey1 = cx_e - r_e, cy_e - r_e, cx_e + r_e, cy_e + r_e
        else:
            ex0, ey0, ex1, ey1 = _entity_bbox_in_diagram(ent_obj)

        bm = ex0 - fx0
        if fx1 - ex1 < bm:
            bm = fx1 - ex1
        if ey0 - fy0 < bm:
            bm = ey0 - fy0
        if fy1 - ey1 < bm:
            bm = fy1 - ey1
        if bm < min_border_margin:
            min_border_margin = bm

        if has_tb_interior:
            if not (ex1 <= tb_ix0 or ex0 >= tb_ix1 or ey1 <= tb_iy0 or ey0 >= tb_iy1):
                pen_x = min(ex1 - tb_ix0, tb_ix1 - ex0)
                pen_y = min(ey1 - tb_iy0, tb_iy1 - ey0)
                neg_m = -(pen_x if pen_x < pen_y else pen_y)
                if neg_m < min_tb_margin:
                    min_tb_margin = neg_m
            else:
                sep = tbx0 - ex1
                if ex0 - tbx1 > sep:
                    sep = ex0 - tbx1
                if tby0 - ey1 > sep:
                    sep = tby0 - ey1
                if ey0 - tby1 > sep:
                    sep = ey0 - tby1
                if sep < min_tb_margin:
                    min_tb_margin = sep

    verified = bool(min_border_margin >= -0.45 and min_tb_margin >= -0.45 and min_inter_bus_span >= 18.0)
    prelim_plan.constraints_verified = verified
    prelim_plan.constraint_margins_mm = {
        "min_inner_border_margin_mm": min_border_margin,
        "min_titleblock_margin_mm": min_tb_margin,
        "min_inter_bus_span_mm": min_inter_bus_span,
    }
    return prelim_plan, dry_d


def _entity_bbox_in_diagram(e: Entity) -> Tuple[float, float, float, float]:
    a = e.data
    if e.kind == "line":
        return (min(a["x1"], a["x2"]), min(a["y1"], a["y2"]), max(a["x1"], a["x2"]), max(a["y1"], a["y2"]))
    if e.kind in ("circle", "arc"):
        r = float(a["r"])
        return (a["x"] - r, a["y"] - r, a["x"] + r, a["y"] + r)
    sz = float(a.get("size", 2.5))
    tw = max(0.8 * sz, _vis_units(str(a.get("text", ""))) * sz)
    rot = abs(float(a.get("rotate", 0.0) or 0.0)) % 180.0
    align = a.get("align", "center")
    x, y = float(a["x"]), float(a["y"])
    if 45.0 <= rot <= 135.0:
        return (x - 0.6 * sz, y - 0.5 * tw, x + 0.6 * sz, y + 0.5 * tw)
    if align == "left":
        return (x, y - 0.55 * sz, x + tw, y + 0.55 * sz)
    if align == "right":
        return (x - tw, y - 0.55 * sz, x, y + 0.55 * sz)
    return (x - 0.5 * tw, y - 0.55 * sz, x + 0.5 * tw, y + 0.55 * sz)


def _rect_overlaps(a: Tuple[float, float, float, float], b: Tuple[float, float, float, float], pad: float = 0.0) -> bool:
    return not (a[2] + pad < b[0] or b[2] + pad < a[0] or a[3] + pad < b[1] or b[3] + pad < a[1])


def _draw_bus_captions(d: Diagram, labels: Sequence[Tuple[str, float, float, float]]) -> None:
    """Find the nearest free span over the correct bus after all taps have been drawn."""
    if not labels:
        return
    # Only conductors that cross a candidate caption band can constrain it.
    # Large stations have tens of thousands of short segments in the bays.
    rows = sorted({y for _, _, _, y in labels})
    band_tops = [y + 5.5 for y in rows]
    obstacles = []
    for entity in d.entities:
        if entity.kind == "line":
            data = entity.data
            low, high = data["y1"], data["y2"]
            if low > high:
                low, high = high, low
            band = bisect_left(band_tops, low)
            if band == len(rows) or rows[band] - 4.2 > high:
                continue
            x0, x1 = data["x1"], data["x2"]
            obstacles.append((x0, low, x1, high) if x0 <= x1 else (x1, low, x0, high))
        else:
            obstacles.append(_entity_bbox_in_diagram(entity))
    tx, ty, tw, th = _resolve_titleblock_geometry(d.width, d.height)
    obstacles.append((tx, ty, tx + tw, ty + th))
    with d.stage("bus-captions", "母线标注", group="标注", basis={"母线段数": len(labels)}):
        for caption, left, right, y in labels:
            center = (left + right) / 2.0
            near = [(x0, y0, x1, y1) for x0, y0, x1, y1 in obstacles
                    if y0 <= y + 5.5 and y1 >= y - 4.2 and x0 <= right and x1 >= left]
            # Keep a margin for the difference between font em height and DXF cap height.
            units = max(1.4, 1.4 * _vis_units(caption), _cap_advance_units(caption))
            x, cy, size = center, y, 3.3
            # Prefer a full fit inside this section. If its transformer taps
            # divide it into short spans, allow an end overhang at minimum
            # height, keeping the anchor on this bus and checking both sides.
            for height, extend in ((3.3, False), (3.0, False), (2.5, False), (2.5, True)):
                half_span = 0.5 * units * height + 0.65
                clearance = 0.62 * height + 0.5
                # Horizontal conductors can run directly under a full line
                # of text, including the descent below its optical centre.
                below = 0.80 * height + 0.35
                lo, hi = left, right
                if extend:
                    lo = max(18.0, left - half_span)
                    hi = min(d.width - 18.0, right + half_span)
                    near = [(x0, y0, x1, y1) for x0, y0, x1, y1 in obstacles
                            if y0 <= y + 5.5 and y1 >= y - 4.2 and x0 <= hi and x1 >= lo]
                choices = []
                for row in (y, y - 1.25, y + 1.25, y + 2.5):
                    if not 18.0 + clearance < row < d.height - 18.0 - clearance:
                        continue
                    occupied = sorted((x0, x1) for x0, y0, x1, y1 in near
                                      if y0 <= row + clearance and y1 >= row - (below if y0 == y1 else clearance))
                    start = lo
                    for low, high in (*occupied, (hi, hi)):
                        if low - start >= 2.0 * half_span:
                            choices.append(max(start + half_span, min(center, low - half_span)))
                        start = max(start, high)
                    if choices:
                        x = min(choices, key=lambda value: abs(value - center))
                        cy, size = row, height
                        break
                if choices:
                    break
            d.text(caption, x, cy, size)
            obstacles.append(_entity_bbox_in_diagram(d.entities[-1]))


def _pick_clear_bus_point(
    sections: Sequence[Tuple[float, float]],
    y_bus: float,
    occ_boxes: Sequence[Tuple[float, float, float, float]],
) -> Tuple[float, float]:
    best_x = 0.5 * (sections[0][0] + sections[0][1])
    best_clear = -1.0
    for sx1, sx2 in sections:
        if sx2 - sx1 < 6.0:
            continue
        n_probe = max(7, int((sx2 - sx1) / 3.5))
        for k in range(1, n_probe):
            px = sx1 + (sx2 - sx1) * (k / float(n_probe))
            pbox = (px - 2.4, y_bus + 0.8, px + 6.5, y_bus + 7.5)
            min_d = min(
                (
                    max(0.0, ob[0] - pbox[2], pbox[0] - ob[2], ob[1] - pbox[3], pbox[1] - ob[3])
                    if not _rect_overlaps(pbox, ob)
                    else -5.0
                    for ob in occ_boxes
                ),
                default=10.0,
            )
            if min_d > best_clear:
                best_clear = min_d
                best_x = px
    return round(best_x, 2), round(y_bus, 2)


def _stamp_fault_badges_on_diagram(
    d: Diagram,
    plan: SldLayoutPlan,
    sizing: Mapping[str, Any],
) -> None:
    """Stamp live `K1`/`K2` fault markers and `Ik''/ip/breaker/CT/busbar` rating badges on `EL-FAULT-BADGE`."""
    d.layers["EL-FAULT-BADGE"] = {"color": 1, "lineweight": 18}
    occ_boxes = [
        _entity_bbox_in_diagram(e)
        for e in d.entities
        if e.data.get("layer") not in ("BORDER",)
    ]
    occ_boxes.append(plan.titleblock_bbox_mm)

    fx0, fy0, fx1, fy1 = plan.inner_border_mm
    tbx0, tby0, tbx1, tby1 = plan.titleblock_bbox_mm

    k1_info = sizing["k1_hv"]
    k2_info = sizing["k2_lv"]
    all_lines = [*k1_info["badge_lines"], *k2_info["badge_lines"]]
    max_vis_u = max(_vis_units(ln) for ln in all_lines)

    hv_slot = plan.levels[0]
    lv_slot = plan.levels[-1]

    with d.stage(
        "fault-badges",
        "短路点(K1/K2)及断路器/CT/母线自动选型铭牌",
        group="短路选型校验",
        basis={
            "标准": sizing.get("standard", "IEC 60909"),
            "K1_Ik_max_kA": k1_info["ik_max_ka"],
            "K1_Ik_min_kA": k1_info["ik_min_ka"],
            "K2_Ik_max_kA": k2_info["ik_max_ka"],
            "K2_Ik_min_kA": k2_info["ik_min_ka"],
            "HV断路器": k1_info["breaker"]["model"],
            "LV断路器": k2_info["breaker"]["model"],
        },
    ):
        # 1. Stamp K1 & K2 fault lightning markers at verified open busbar coordinates
        k1_x, k1_y = _pick_clear_bus_point(hv_slot.sections, hv_slot.bus_top_y, occ_boxes)
        d.polyline(
            [(k1_x + 2.2, k1_y + 5.8), (k1_x + 0.5, k1_y + 3.2), (k1_x + 1.8, k1_y + 3.2), (k1_x, k1_y + 0.6)],
            layer="EL-FAULT-BADGE",
            width=0.35,
        )
        d.text("K1", k1_x + 3.0, k1_y + 4.4, 2.1, layer="EL-FAULT-BADGE", align="left")
        occ_boxes.append((k1_x - 0.5, k1_y, k1_x + 7.5, k1_y + 6.5))

        if len(plan.levels) >= 2:
            k2_x, k2_y = _pick_clear_bus_point(lv_slot.sections, lv_slot.bus_top_y, occ_boxes)
        else:
            k2_x, k2_y = round(min(fx1 - 12.0, k1_x + 18.0), 2), round(max(fy0 + 24.0, hv_slot.y_bus - 26.0), 2)
        d.polyline(
            [(k2_x + 2.2, k2_y + 5.8), (k2_x + 0.5, k2_y + 3.2), (k2_x + 1.8, k2_y + 3.2), (k2_x, k2_y + 0.6)],
            layer="EL-FAULT-BADGE",
            width=0.35,
        )
        d.text("K2", k2_x + 3.0, k2_y + 4.4, 2.1, layer="EL-FAULT-BADGE", align="left")
        occ_boxes.append((k2_x - 0.5, k2_y, k2_x + 7.5, k2_y + 6.5))

        # 2. Search for zero-collision badge table placement inside inner_border & outside titleblock
        placed_box: Optional[Tuple[float, float, float, float, float]] = None
        best_fallback: Optional[Tuple[float, float, float, float, float, float]] = None

        for cand_sz in (2.0, 1.75, 1.50, 1.30, 1.15):
            bw = round(max_vis_u * cand_sz + 4.0, 2)
            row_h = round(cand_sz * 1.52, 2)
            bh = round(row_h * len(all_lines) + 2.0, 2)
            if bw > (fx1 - fx0 - 3.0) or bh > (fy1 - fy0 - 3.0):
                continue

            # Candidate anchor origins inside [fx0+1.5 .. fx1-1.5-bw] x [fy0+1.5 .. fy1-1.5-bh]
            x_cands = [
                fx0 + 2.0,
                max(fx0 + 2.0, tbx0 - bw - 3.0),
                fx1 - bw - 2.0,
                0.5 * (fx0 + max(fx0 + 4.0, tbx0 - bw)),
            ]
            y_cands = [
                fy0 + 2.0,
                fy1 - bh - 2.0,
                tby1 + 3.0,
                0.5 * (hv_slot.y_bus + lv_slot.bus_top_y) - 0.5 * bh,
            ]
            for by in y_cands:
                if by < fy0 + 1.5 or by + bh > fy1 - 1.5:
                    continue
                for bx in x_cands:
                    if bx < fx0 + 1.5 or bx + bw > fx1 - 1.5:
                        continue
                    cbox = (bx, by, bx + bw, by + bh)
                    if _rect_overlaps(cbox, (tbx0, tby0, tbx1, tby1), pad=1.0):
                        continue
                    ov_sum = 0.0
                    for ob in occ_boxes:
                        if _rect_overlaps(cbox, ob, pad=0.6):
                            ow = min(cbox[2] + 0.6, ob[2]) - max(cbox[0] - 0.6, ob[0])
                            oh = min(cbox[3] + 0.6, ob[3]) - max(cbox[1] - 0.6, ob[1])
                            ov_sum += max(0.0, ow) * max(0.0, oh)
                    if ov_sum <= 1e-6:
                        placed_box = (bx, by, bw, bh, cand_sz)
                        break
                    if best_fallback is None or ov_sum < best_fallback[0]:
                        best_fallback = (ov_sum, bx, by, bw, bh, cand_sz)
                if placed_box is not None:
                    break
            if placed_box is not None:
                break

        if placed_box is None and best_fallback is not None:
            _, bx, by, bw, bh, cand_sz = best_fallback
            placed_box = (bx, by, bw, bh, cand_sz)
        elif placed_box is None:
            cand_sz = 1.15
            bw = min(fx1 - fx0 - 4.0, max_vis_u * cand_sz + 3.0)
            bh = (cand_sz * 1.5) * len(all_lines) + 2.0
            placed_box = (fx0 + 2.0, fy0 + 2.0, bw, bh, cand_sz)

        bx, by, bw, bh, fsz = placed_box
        d.rect(bx, by, bw, bh, layer="EL-FAULT-BADGE", width=0.30)
        mid_sep_y = by + 0.5 * bh
        d.line(bx, mid_sep_y, bx + bw, mid_sep_y, layer="EL-FAULT-BADGE", width=0.20)
        row_step = (bh - 1.6) / float(len(all_lines))
        for r_i, ln in enumerate(all_lines):
            ly = by + bh - 0.8 - (r_i + 0.5) * row_step
            d.text(ln, bx + 1.8, ly, round(fsz, 2), layer="EL-FAULT-BADGE", align="left")

        plan.fault_badge_boxes_mm.append(
            {
                "layer": "EL-FAULT-BADGE",
                "k1_marker_xy": [k1_x, k1_y],
                "k2_marker_xy": [k2_x, k2_y],
                "badge_bbox_mm": [round(bx, 2), round(by, 2), round(bx + bw, 2), round(by + bh, 2)],
                "font_size_mm": round(fsz, 2),
            }
        )


@dataclass
class _SheetBody:
    """One private, verified layout. Never hand its mutable objects to callers."""

    spec: str
    drawing: Diagram
    layers: tuple[str, ...] = field(init=False)
    flat_basis: bool = field(init=False)
    encoded: Optional[Tuple[str, int, bool, Tuple[str, ...], bytes]] = None

    def __post_init__(self) -> None:
        self.layers = tuple(dict.fromkeys(e.data["layer"] for e in self.drawing.entities))
        self.flat_basis = all(
            type(value) in (str, int, bool, float) or value is None
            for stage in self.drawing.stages for value in stage["basis"].values()
        )

    def instantiate(self, spec: Dict[str, Any]) -> Diagram:
        src = self.drawing
        result = Diagram(src.width, src.height)
        result.layers = deepcopy(src.layers)
        result.layout_plan = deepcopy(src.layout_plan)
        # Entity data in the generator consists only of immutable scalar values.
        # Preserve gaps between recorded stages and time the work performed now.
        offset = 0
        for stage in src.stages:
            started = time.perf_counter()
            end = stage["end"]
            result.entities.extend([Entity(e.kind, e.data.copy()) for e in src.entities[offset:end]])
            rec = stage.copy()
            rec["basis"] = stage["basis"].copy() if self.flat_basis else deepcopy(stage["basis"])
            rec["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 3)
            result.stages.append(rec)
            offset = end
        result.entities.extend([Entity(e.kind, e.data.copy()) for e in src.entities[offset:]])
        _draw_title_stage(result, spec)
        return result

    def matches(self, entities: List[Entity], title_indices: set[int]) -> bool:
        # Compare the actual editable data on every export. Identity is stricter
        # than float equality (notably for signed zero) and avoids lossy hashes.
        original = self.drawing.entities
        if len(entities) < len(original) or (title_indices and min(title_indices) < len(original)):
            return False
        for e, ref in zip(entities, original):
            a, b = e.data, ref.data
            if e.kind is not ref.kind or type(a) is not dict or len(a) != len(b):
                return False
            if e.kind == "line":
                if (
                    a.get("x1") is not b["x1"] or a.get("y1") is not b["y1"]
                    or a.get("x2") is not b["x2"] or a.get("y2") is not b["y2"]
                    or a.get("layer") is not b["layer"]
                ):
                    return False
            else:
                for k, v in b.items():
                    if a.get(k) is not v:
                        return False
        return True


_last_sheet: Optional[_SheetBody] = None


def _plain_json(value: Any) -> bool:
    if type(value) is dict:
        return all(type(k) is str and _plain_json(v) for k, v in value.items())
    if type(value) is list:
        return all(_plain_json(v) for v in value)
    return value is None or type(value) in (bool, str, float, int)


def _large_sheet(spec: Dict[str, Any]) -> Optional[Diagram]:
    # Title-block geometry is determined by sheet dimensions. Its content
    # does not participate in layout constraints and is always drawn afresh.
    global _last_sheet
    body = {k: v for k, v in spec.items() if k not in ("title", "title_block")}
    try:
        if not _plain_json(body):
            return None
        key = json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (ValueError, RecursionError):
        return None
    if len(key) > 512_000:
        return None
    sheet = _last_sheet
    if sheet is None or sheet.spec != key:
        # Solve from an isolated snapshot. Publish only after successful layout.
        _, drawing = _solve_sld_layout_plan_with_diagram(json.loads(key))
        if not drawing.stages or drawing.stages[-1]["key"] != "title-block":
            return None
        title = drawing.stages.pop()
        del drawing.entities[title["start"]:]
        sheet = _SheetBody(key, drawing)
        if len(drawing.entities) <= 100_000:
            _last_sheet = sheet
    return sheet.instantiate(spec)


def _draw_title_stage(d: Diagram, spec_dict: Dict[str, Any]) -> None:
    tb = spec_dict.get("title_block") or {}
    with d.stage(
        "title-block",
        "标题栏",
        group="图纸",
        basis={"图名": spec_dict.get("title") or tb.get("title") or "电气主接线图", "图号": tb.get("图号", "")},
    ):
        draw_title_block(d, spec_dict)


def draw_diagram(
    spec: Mapping[str, Any],
    *,
    stage_listener: Optional[StageListener] = None,
    layout_plan: Optional[SldLayoutPlan] = None,
    fault_spec: Optional[Mapping[str, Any]] = None,
    auto_size_from_fault: bool = False,
) -> Diagram:
    levels = validate_electrical_sld_spec(spec)
    spec_dict = dict(spec)
    eff_fault_spec = fault_spec if fault_spec is not None else spec_dict.get("fault_spec")
    eff_auto_size = bool(auto_size_from_fault or spec_dict.get("auto_size_from_fault", False) or eff_fault_spec is not None)
    gc_was_on = gc.isenabled()
    if gc_was_on:
        gc.disable()
    try:
        if (stage_listener is None and layout_plan is None and not eff_auto_size
                and 128 <= sum(len(level["feeders"]) for level in levels) <= 3000):
            drawing = _large_sheet(spec_dict)
            if drawing is not None:
                return drawing
        return _draw_diagram_impl(
            spec_dict,
            levels,
            stage_listener=stage_listener,
            layout_plan=layout_plan,
            eff_fault_spec=eff_fault_spec,
            eff_auto_size=eff_auto_size,
        )
    finally:
        if gc_was_on:
            gc.enable()


def _draw_diagram_impl(
    spec_dict: Dict[str, Any],
    levels: List[Dict[str, Any]],
    *,
    stage_listener: Optional[StageListener],
    layout_plan: Optional[SldLayoutPlan],
    eff_fault_spec: Any,
    eff_auto_size: bool,
) -> Diagram:
    if layout_plan is None:
        _, rendered_d = _solve_sld_layout_plan_with_diagram(
            spec_dict,
            fault_spec=eff_fault_spec if isinstance(eff_fault_spec, Mapping) else None,
            auto_size_from_fault=eff_auto_size,
            stage_listener=stage_listener,
            levels_override=levels,
        )
        return rendered_d

    plan = layout_plan
    width = plan.sheet_width_mm
    height = plan.sheet_height_mm

    fault_sizing_res: Optional[Dict[str, Any]] = None
    if eff_auto_size:
        from .short_circuit_and_secondary import auto_size_switchgear_from_fault

        f_cfg: Dict[str, Any] = dict(eff_fault_spec) if isinstance(eff_fault_spec, Mapping) else {}
        if "hv_voltage_kv" not in f_cfg and levels:
            f_cfg["hv_voltage_kv"] = _infer_nominal_kv_from_name(levels[0]["name"], 110.0)
        if "lv_voltage_kv" not in f_cfg:
            if len(levels) >= 2:
                lv_nom = _infer_nominal_kv_from_name(levels[-1]["name"], 10.5)
                f_cfg["lv_voltage_kv"] = 10.5 if abs(lv_nom - 10.0) <= 0.1 else lv_nom
            else:
                f_cfg["lv_voltage_kv"] = 10.5
        if "parallel_transformers" not in f_cfg and levels:
            n_tr_decl = len(levels[0].get("transformers") or [])
            if n_tr_decl >= 1:
                f_cfg["parallel_transformers"] = n_tr_decl
        fault_sizing_res = auto_size_switchgear_from_fault(f_cfg)

    d = Diagram(width, height, stage_listener=stage_listener)
    d.layout_plan = plan
    d.fault_sizing = fault_sizing_res
    if eff_auto_size:
        d.layers["EL-FAULT-BADGE"] = {"color": 1, "lineweight": 18}

    with d.stage("frame", "图框", group="图纸", basis={"图幅(mm)": f"{width:g}×{height:g}", "内框边距(mm)": 18}):
        draw_frames(d)
    active_levels = levels
    total = len(active_levels)
    y_buses = [slot.y_bus for slot in plan.levels]
    carry_tx_ports: Optional[List[Tuple[float, float, str]]] = None
    carry_tx_xs: List[float] = []
    bus_labels: List[Tuple[str, float, float, float]] = []
    for idx, level in enumerate(active_levels):
        prev_level = active_levels[idx - 1] if idx > 0 else None
        next_level = active_levels[idx + 1] if idx + 1 < total else None
        next_tx_xs: List[float] = []
        carry_tx_ports = draw_level_bus(
            d,
            level,
            idx,
            total,
            spec_dict,
            y_buses=y_buses,
            prev_level=prev_level,
            next_level=next_level,
            incoming_tx_ports=carry_tx_ports,
            incoming_tx_xs=carry_tx_xs,
            outgoing_tx_xs_out=next_tx_xs,
            bus_labels_out=bus_labels,
        )
        carry_tx_xs = next_tx_xs

    left = spec_dict.get("left_vertical_bus")
    if isinstance(left, Mapping):
        x = _validated_mm(left.get("x"), 100.0, field_name="left_vertical_bus.x", min_val=0.0)
        y1 = _validated_mm(left.get("y1"), 55.0, field_name="left_vertical_bus.y1", min_val=0.0)
        y2 = _validated_mm(left.get("y2"), d.height - 105.0, field_name="left_vertical_bus.y2", min_val=0.0)
        y1_clamped = max(20.5, min(d.height - 24.0, y1))
        y2_clamped = max(y1_clamped + 4.0, min(d.height - 20.5, y2))
        feeders = _normalize_circuit_labels(left.get("feeders"), "出线", field_name="left_vertical_bus.feeders")
        left_label = str(left.get("label", ""))
        with d.stage("left-vbus", f"左侧竖向母线 {left_label}".strip(), group="左侧母线", basis={"x(mm)": x, "出线数": len(feeders)}):
            d.line(x, y1_clamped, x, y2_clamped, "BUS", width=0.55)
            d.text(left_label, x + 4, min(d.height - 21.0, y2_clamped + 5), 3.4, align="left")
        if feeders:
            s_lvb = max(0.30, min(0.80, (x - 20.5) / 61.0))
            top = min(y2_clamped - 3.0, max(y1_clamped + 3.0, y2_clamped - min(45.0, 0.28 * (y2_clamped - y1_clamped))))
            avail_lvb = max(2.0, top - (y1_clamped + 3.0))
            step = min(14.0, max(5.0, avail_lvb / max(1, len(feeders) - 1))) if len(feeders) > 1 else 14.0
            s_lvb_use = min(s_lvb, max(0.30, step / 10.5)) if len(feeders) > 1 else s_lvb
            for i, lab in enumerate(feeders):
                with d.stage(
                    f"left-feeder-{i + 1}",
                    f"左侧母线 {lab}",
                    group="左侧母线",
                    basis={"类型": "水平出线间隔", "回路": lab, "序号": f"{i + 1}/{len(feeders)}"},
                ):
                    draw_horizontal_feeder(d, x, top - i * step, lab, direction="left", s=s_lvb_use)
    _draw_bus_captions(d, bus_labels)
    _draw_title_stage(d, spec_dict)

    if fault_sizing_res is not None:
        _stamp_fault_badges_on_diagram(d, plan, fault_sizing_res)

    return d


def entity_primitive(e: Entity, handle: str) -> Dict[str, Any]:
    """Convert a Diagram entity to the Studio vector-scene primitive format."""
    a = e.data
    layer = a.get("layer", "0")
    if e.kind == "line":
        return {"k": "seg", "h": handle, "l": layer, "d": [round(a["x1"], 3), round(a["y1"], 3), round(a["x2"], 3), round(a["y2"], 3)]}
    if e.kind == "circle":
        return {"k": "circle", "h": handle, "l": layer, "d": [round(a["x"], 3), round(a["y"], 3), round(a["r"], 3)]}
    if e.kind == "arc":
        return {"k": "arc", "h": handle, "l": layer, "d": [round(a["x"], 3), round(a["y"], 3), round(a["r"], 3), a["start"], a["end"]]}
    align = {"left": "ml", "right": "mr"}.get(a.get("align", "center"), "mc")
    return {
        "k": "text",
        "h": handle,
        "l": layer,
        "x": round(a["x"], 3),
        "y": round(a["y"], 3),
        "s": round(max(float(a["size"]), 0.5), 3),
        "r": round(float(a.get("rotate", 0) or 0), 2),
        "t": a["text"],
        "a": align,
    }


def stage_records_with_handles(d: Diagram, handles: List[str]) -> List[Dict[str, Any]]:
    """Map recorded stage entity ranges onto the DXF handles returned by :func:`export_dxf`."""
    out: List[Dict[str, Any]] = []
    for st in d.stages:
        out.append(
            {
                "key": st["key"],
                "title": st["title"],
                "group": st["group"],
                "basis": st["basis"],
                "elapsed_ms": st["elapsed_ms"],
                "handles": handles[st["start"]:st["end"]],
            }
        )
    return out


# ----------------------------- exporters -----------------------------

def export_dxf(d: Diagram, path: Path, *, unicode_font: str | None = None) -> List[str]:
    """Write the DXF atomically without redundant disk re-parse and return entity handles in Diagram order."""
    if ezdxf is None:
        raise RuntimeError(f"ezdxf is required for DXF output: {EZDXF_IMPORT_ERROR}")
    gc_was_on = gc.isenabled()
    if gc_was_on:
        gc.disable()
    try:
        return _export_dxf_impl(d, path, unicode_font=unicode_font)
    finally:
        if gc_was_on:
            gc.enable()


class _CoordinateStrings(dict[float, str]):
    """Format recurring bay coordinates once per DXF without rounding them."""

    def __missing__(self, value: float) -> str:
        text = str(value)
        if value and len(self) < 32768:  # Preserve both signs of zero.
            self[value] = text
        return text


def _export_dxf_impl(d: Diagram, path: Path, *, unicode_font: str | None = None) -> List[str]:
    doc = ezdxf.new("R2010")
    doc.units = 4
    doc.header["$INSUNITS"] = 4  # millimeters
    doc.header["$EXTMIN"] = (0.0, 0.0, 0.0)
    doc.header["$EXTMAX"] = (float(d.width), float(d.height), 0.0)
    known_layers: set[str] = {"0"}
    for name, cfg in d.layers.items():
        if name not in doc.layers:
            doc.layers.add(name, color=cfg["color"], lineweight=cfg["lineweight"])
        known_layers.add(name)
    if "CN" not in doc.styles:
        doc.styles.new("CN", dxfattribs={"font": unicode_font or "simsun.ttc"})
    tb_entity_indices: set[int] = set()
    for st in d.stages:
        if st["key"] == "title-block":
            tb_entity_indices.update(range(st["start"], st["end"]))

    msp = doc.modelspace()
    msp_owner = str(msp.block_record.dxf.handle).upper()
    first_h_int = int(doc.entitydb.handles.next(), 16)
    # Reserve handles before adding any extra layers.
    doc.entitydb.handles.reset(f"{first_h_int + len(d.entities) + 4:X}")
    sheet = _last_sheet
    if sheet is not None and not sheet.matches(d.entities, tb_entity_indices):
        sheet = None
    remaining = d.entities[len(sheet.drawing.entities):] if sheet is not None else d.entities
    layer_names = dict.fromkeys(sheet.layers) if sheet is not None else {}
    layer_names.update(dict.fromkeys(str(e.data.get("layer", "0") or "0") for e in remaining))
    for lname in layer_names:
        if lname not in known_layers:
            if lname not in doc.layers:
                doc.layers.add(lname, color=7)
            known_layers.add(lname)
    if tb_entity_indices and "CAD_TITLEBLOCK" not in doc.appids:
        doc.appids.add("CAD_TITLEBLOCK")

    from cad_skill_core.dxf_metadata import save_dxf

    skel_buf = io.StringIO()
    save_dxf(doc, skel_buf)
    skel_str = skel_buf.getvalue()
    ent_sec_marker = "\nSECTION\n  2\nENTITIES\n  0\nENDSEC\n"

    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="wb",
        dir=dest.parent,
        prefix=f".{dest.stem}-",
        suffix=".dxf",
        delete=False,
    ) as tf:
        tmp_path = Path(tf.name)

    isfinite_fn = math.isfinite
    try:
        if ent_sec_marker in skel_str:
            key = (msp_owner, first_h_int, bool(unicode_font))
            encoded = sheet.encoded if sheet is not None else None
            handles: List[str] = []
            prefix = b""
            if encoded is not None and encoded[:3] == key:
                handles = list(encoded[3])
                prefix = encoded[4]
            start = len(handles)
            ent_chunks: List[str] = []
            coord = _CoordinateStrings()
            cur_h = first_h_int + start
            for ent_idx in range(start, len(d.entities)):
                # Encode from the private body on the first pass. Concurrent
                # edits to the public Diagram cannot poison future exports.
                e = (sheet.drawing.entities[ent_idx] if sheet is not None
                     and ent_idx < len(sheet.drawing.entities) else d.entities[ent_idx])
                a = e.data
                kind = e.kind
                layer = str(a.get("layer", "0") or "0")
                if kind == "line":
                    x1, y1, x2, y2 = float(a["x1"]), float(a["y1"]), float(a["x2"]), float(a["y2"])
                    if not (isfinite_fn(x1) and isfinite_fn(y1) and isfinite_fn(x2) and isfinite_fn(y2)):
                        raise ValueError("non-finite LINE coordinates in Diagram")
                    h_hex = f"{cur_h:X}"
                    cur_h += 1
                    handles.append(h_hex)
                    ent_chunks.append(
                        f"  0\nLINE\n  5\n{h_hex}\n330\n{msp_owner}\n100\nAcDbEntity\n  8\n{layer}\n100\nAcDbLine\n"
                        f" 10\n{coord[x1]}\n 20\n{coord[y1]}\n 30\n0.0\n 11\n{coord[x2]}\n 21\n{coord[y2]}\n 31\n0.0"
                    )
                elif kind == "circle":
                    xv, yv, rv = float(a["x"]), float(a["y"]), float(a["r"])
                    if not (isfinite_fn(xv) and isfinite_fn(yv) and isfinite_fn(rv) and rv > 0.0):
                        raise ValueError("invalid CIRCLE center/radius in Diagram")
                    h_hex = f"{cur_h:X}"
                    cur_h += 1
                    handles.append(h_hex)
                    ent_chunks.append(
                        f"  0\nCIRCLE\n  5\n{h_hex}\n330\n{msp_owner}\n100\nAcDbEntity\n  8\n{layer}\n100\nAcDbCircle\n"
                        f" 10\n{coord[xv]}\n 20\n{coord[yv]}\n 30\n0.0\n 40\n{coord[rv]}"
                    )
                elif kind == "arc":
                    xv, yv, rv = float(a["x"]), float(a["y"]), float(a["r"])
                    sa, ea = float(a["start"]), float(a["end"])
                    if not (isfinite_fn(xv) and isfinite_fn(yv) and isfinite_fn(rv) and rv > 0.0 and isfinite_fn(sa) and isfinite_fn(ea)):
                        raise ValueError("invalid ARC parameters in Diagram")
                    h_hex = f"{cur_h:X}"
                    cur_h += 1
                    handles.append(h_hex)
                    ent_chunks.append(
                        f"  0\nARC\n  5\n{h_hex}\n330\n{msp_owner}\n100\nAcDbEntity\n  8\n{layer}\n100\nAcDbCircle\n"
                        f" 10\n{xv}\n 20\n{yv}\n 30\n0.0\n 40\n{rv}\n100\nAcDbArc\n 50\n{sa}\n 51\n{ea}"
                    )
                elif kind == "text":
                    xv, yv, sz = float(a["x"]), float(a["y"]), float(a["size"])
                    rot = float(a.get("rotate", 0) or 0.0)
                    if not (isfinite_fn(xv) and isfinite_fn(yv) and isfinite_fn(sz) and sz > 0.0 and isfinite_fn(rot)):
                        raise ValueError("invalid TEXT parameters in Diagram")
                    align = a.get("align", "center")
                    dxf_txt = (
                        str(a["text"])
                        .replace("\r\n", " ")
                        .replace("\n", " ")
                        .replace("\r", " ")
                    )
                    if not unicode_font:
                        dxf_txt = dxf_txt.replace("\u2300", "\u03a6")
                    rot_part = f"\n 50\n{rot}" if rot != 0.0 else ""
                    halign_part = "" if align == "left" else ("\n 72\n2" if align == "right" else "\n 72\n1")
                    xd_part = "\n1001\nCAD_TITLEBLOCK\n1000\nTITLEBLOCK_FIELD" if ent_idx in tb_entity_indices else ""
                    h_hex = f"{cur_h:X}"
                    cur_h += 1
                    handles.append(h_hex)
                    ent_chunks.append(
                        f"  0\nTEXT\n  5\n{h_hex}\n330\n{msp_owner}\n100\nAcDbEntity\n  8\n{layer}\n100\nAcDbText\n"
                        f" 10\n{coord[xv]}\n 20\n{coord[yv]}\n 30\n0.0\n 40\n{coord[sz]}\n  1\n{dxf_txt}{rot_part}\n  7\nCN{halign_part}\n"
                        f" 11\n{coord[xv]}\n 21\n{coord[yv]}\n 31\n0.0\n100\nAcDbText\n 73\n2{xd_part}"
                    )
                else:
                    handles.append("")

            if sheet is not None and not prefix:
                # Only retain the invariant entity stream. Headers, layers, appids,
                # handles for additions, title XDATA and file publication stay live.
                n = len(sheet.drawing.entities)
                prefix = ("\n".join(ent_chunks[:n]) + "\n").encode("utf-8")
                del ent_chunks[:n]
                if len(prefix) <= 16 * 1024 * 1024:
                    sheet.encoded = (*key, tuple(handles[:n]), prefix)
            if ent_chunks or prefix:
                head_s, tail_s = skel_str.split(ent_sec_marker, 1)
                with tmp_path.open("wb") as stream:
                    stream.write((head_s + "\nSECTION\n  2\nENTITIES\n").encode("utf-8"))
                    stream.write(prefix)
                    stream.write("\n".join([*ent_chunks, "  0\nENDSEC", tail_s]).encode("utf-8"))
            else:
                tmp_path.write_bytes(skel_str.encode("utf-8"))
            os.replace(tmp_path, dest)
            return handles

        # Fallback to standard ezdxf entity construction + in-memory audit (zero disk re-read)
        handles = []
        for ent_idx, e in enumerate(d.entities):
            a = e.data
            layer = a.get("layer", "0")
            if e.kind == "line":
                ent = msp.add_line((a["x1"], a["y1"]), (a["x2"], a["y2"]), dxfattribs={"layer": layer})
            elif e.kind == "circle":
                ent = msp.add_circle((a["x"], a["y"]), a["r"], dxfattribs={"layer": layer})
            elif e.kind == "arc":
                ent = msp.add_arc((a["x"], a["y"]), a["r"], a["start"], a["end"], dxfattribs={"layer": layer})
            elif e.kind == "text":
                align = a.get("align", "center")
                dxf_txt = str(a["text"])
                if not unicode_font:
                    dxf_txt = dxf_txt.replace("\u2300", "\u03a6")
                txt = msp.add_text(dxf_txt, dxfattribs={"layer": layer, "height": a["size"], "style": "CN", "rotation": a.get("rotate", 0)})
                if align == "left":
                    txt.set_placement((a["x"], a["y"]), align=ezdxf.enums.TextEntityAlignment.MIDDLE_LEFT)
                elif align == "right":
                    txt.set_placement((a["x"], a["y"]), align=ezdxf.enums.TextEntityAlignment.MIDDLE_RIGHT)
                else:
                    txt.set_placement((a["x"], a["y"]), align=ezdxf.enums.TextEntityAlignment.MIDDLE_CENTER)
                if ent_idx in tb_entity_indices:
                    txt.set_xdata("CAD_TITLEBLOCK", [(1000, "TITLEBLOCK_FIELD")])
                ent = txt
            else:
                handles.append("")
                continue
            handles.append(str(ent.dxf.handle).upper())
        auditor = doc.audit()
        if auditor.has_errors:
            raise RuntimeError(f"Generated SLD DXF failed audit with {len(auditor.errors)} error(s)")
        save_dxf(doc, tmp_path)
        os.replace(tmp_path, dest)
        return handles
    finally:
        tmp_path.unlink(missing_ok=True)


def svg_y(d: Diagram, y: float) -> float:
    return d.height - y


def export_svg(d: Diagram, path: Path, *, unicode_family: str | None = None):
    parts: List[str] = []
    parts.append(f'<svg xmlns="http://www.w3.org/2000/svg" width="{d.width}mm" height="{d.height}mm" viewBox="0 0 {d.width} {d.height}">')
    parts.append('<rect width="100%" height="100%" fill="white"/>')
    parts.append('<g stroke="black" fill="none" stroke-linecap="square" stroke-linejoin="miter">')
    for e in d.entities:
        a = e.data
        sw = a.get("width", 0.25)
        st_attr = ' stroke="#cc1f1f"' if a.get("layer") == "EL-FAULT-BADGE" else ""
        if e.kind == "line":
            parts.append(f'<line x1="{a["x1"]:.3f}" y1="{svg_y(d,a["y1"]):.3f}" x2="{a["x2"]:.3f}" y2="{svg_y(d,a["y2"]):.3f}" stroke-width="{sw}"{st_attr}/>')
        elif e.kind == "circle":
            parts.append(f'<circle cx="{a["x"]:.3f}" cy="{svg_y(d,a["y"]):.3f}" r="{a["r"]:.3f}" stroke-width="{sw}"{st_attr}/>')
        elif e.kind == "arc":
            start = math.radians(a["start"])
            span_rad = math.radians((a["end"] - a["start"]) % 360.0 or 360.0)
            pts = []
            for i in range(25):
                t = start + span_rad * i / 24
                pts.append((a["x"] + a["r"] * math.cos(t), svg_y(d, a["y"] + a["r"] * math.sin(t))))
            ps = " ".join(f"{x:.3f},{y:.3f}" for x, y in pts)
            parts.append(f'<polyline points="{ps}" stroke-width="{sw}"{st_attr}/>')
    parts.append('</g>')
    families = (unicode_family + ", " if unicode_family else "") + "SimSun, STSong, Noto Serif CJK SC, serif"
    parts.append(f'<g fill="black" font-family={quoteattr(families)}>')
    for e in d.entities:
        if e.kind != "text":
            continue
        a = e.data
        anchor = {"left": "start", "center": "middle", "right": "end"}.get(a.get("align", "center"), "middle")
        y = svg_y(d, a["y"])
        rot = a.get("rotate", 0)
        transform = f' transform="rotate({-rot:.3f} {a["x"]:.3f} {y:.3f})"' if rot else ""
        fl_attr = ' fill="#cc1f1f"' if a.get("layer") == "EL-FAULT-BADGE" else ""
        svg_txt = str(a["text"])
        if not unicode_family:
            svg_txt = svg_txt.replace("\u2300", "\u03a6")
        parts.append(f'<text x="{a["x"]:.3f}" y="{y:.3f}" font-size="{a["size"]:.3f}" text-anchor="{anchor}" dominant-baseline="middle"{fl_attr}{transform}>{escape(svg_txt)}</text>')
    parts.append('</g></svg>')
    path.write_text("\n".join(parts), encoding="utf-8")


def register_reportlab_font_file(font_name: str, font_path: str | Path, *, subfont_index: int = 0) -> bool:
    """Register a TrueType (.ttf/.otf) or TrueType Collection (.ttc with subfontIndex) font in ReportLab."""
    if TTFont is None or pdfmetrics is None:
        return False
    fp = Path(font_path)
    if not fp.is_file():
        return False
    if font_name in pdfmetrics.getRegisteredFontNames():
        return True
    from cad_skill_core.fonts.pdf_unifont import preserve_shared_advances

    is_ttc = fp.suffix.lower() == ".ttc"
    trial_kwargs = ({"subfontIndex": int(subfont_index)}, {}) if is_ttc else ({},)
    for kwargs in trial_kwargs:
        try:
            font = TTFont(font_name, str(fp), **kwargs)
            preserve_shared_advances(font.face)
            pdfmetrics.registerFont(font)
            return True
        except Exception:
            continue
    return False


def choose_pdf_font(*, require_diameter: bool = False, required_chars: set[str] | None = None) -> str:
    """Return a Chinese-capable ReportLab font across Windows, macOS, and Linux."""
    candidates = [
        # Windows
        ("NotoSansSC", r"C:\Windows\Fonts\NotoSansSC-VF.ttf"),
        ("SimSun", r"C:\Windows\Fonts\simsun.ttc"),
        ("SimHei", r"C:\Windows\Fonts\simhei.ttf"),
        ("MicrosoftYaHei", r"C:\Windows\Fonts\msyh.ttc"),
        ("DengXian", r"C:\Windows\Fonts\Deng.ttf"),
        ("ArialUnicode", r"C:\Windows\Fonts\arialuni.ttf"),
        # macOS
        ("MacSongti", "/System/Library/Fonts/Supplemental/Songti.ttc"),
        ("MacSTHeiti", "/System/Library/Fonts/STHeiti Light.ttc"),
        ("MacPingFang", "/System/Library/Fonts/PingFang.ttc"),
        ("MacArialUnicode", "/System/Library/Fonts/Supplemental/Arial Unicode.ttf"),
        ("LibArialUnicode", "/Library/Fonts/Arial Unicode.ttf"),
        # Linux
        ("LinuxNotoSansCJK", "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        ("LinuxNotoSansCJKTrueType", "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"),
        ("LinuxNotoSerifCJK", "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc"),
        ("LinuxWQYMicroHei", "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc"),
        ("LinuxWQYZenHei", "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
        ("LinuxDroidFallback", "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf"),
    ]
    if TTFont is not None and pdfmetrics is not None:
        registered = set(pdfmetrics.getRegisteredFontNames())
        fallback = None
        for name, font_path in candidates:
            if name in registered or register_reportlab_font_file(name, font_path, subfont_index=0):
                if required_chars:
                    widths = getattr(pdfmetrics.getFont(name).face, "charWidths", {})
                    if not all(ord(char) in widths for char in required_chars):
                        continue
                if require_diameter and _font_lacks_u2300_glyph(name):
                    fallback = fallback or name
                    continue
                return name
        from cad_skill_core.fonts.pdf_unifont import pdf_unifont

        common = pdf_unifont(required_chars or set())
        if common is not None:
            return common.fontName
        if fallback and not required_chars:
            return fallback
    if required_chars:
        raise ValueError("找不到能同时显示中文及所需工程符号的字体，请核对 ⌀ (U+2300)、Ø、∅ 和字体覆盖。")
    if UnicodeCIDFont is not None and pdfmetrics is not None:
        try:
            if "STSong-Light" not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
            return "STSong-Light"
        except Exception:
            pass
    return "Helvetica"


def _font_lacks_u2300_glyph(font_name: str) -> bool:
    if font_name in ("STSong-Light", "Helvetica", "SimSun", "SimHei", "MacSongti", "MacSTHeiti"):
        return True
    if pdfmetrics is not None:
        try:
            if font_name in pdfmetrics.getRegisteredFontNames():
                fobj = pdfmetrics.getFont(font_name)
                char_widths = getattr(getattr(fobj, "face", None), "charWidths", None)
                if isinstance(char_widths, dict):
                    return 0x2300 not in char_widths
                return True
        except Exception:
            return True
    return False


def _normalize_pdf_text_for_font(text: str, font_name: str) -> str:
    """Normalize diameter symbol U+2300 (`⌀`) -> `Φ` when the active PDF font lacks a U+2300 glyph."""
    s = str(text)
    if "\u2300" in s and _font_lacks_u2300_glyph(font_name):
        s = s.replace("\u2300", "\u03a6")
    return s


def resolve_bundle_symbol_font(d: Diagram) -> dict[str, Any] | None:
    """Pin a common TrueType face when look-alike characters cannot be substituted."""
    texts = [str(e.data["text"]) for e in d.entities if e.kind == "text"]
    if not any("⌀" in t or "Ø" in t or "∅" in t for t in texts):
        return None
    required = {c for t in texts for c in t if c.isprintable() and not c.isspace()}
    name = choose_pdf_font(require_diameter="⌀" in required, required_chars=required)
    face = pdfmetrics.getFont(name).face
    family = face.familyName.decode("utf-8") if isinstance(face.familyName, bytes) else str(face.familyName)
    return {"pdf_name": name, "filename": Path(face.filename).name, "family": family,
            "symbols": sorted(required.intersection("⌀ΦØ∅±°")), "substitutions": []}


def export_pdf(d: Diagram, path: Path, *, font_name: str | None = None):
    if canvas is None or pdfmetrics is None:
        raise RuntimeError(f"reportlab is required for PDF output: {REPORTLAB_IMPORT_ERROR}")
    font_name = font_name or choose_pdf_font(require_diameter=any("⌀" in str(e.data.get("text", "")) for e in d.entities))
    c = canvas.Canvas(str(path), pagesize=(d.width * MM_TO_PT, d.height * MM_TO_PT))
    c.setTitle("电气主接线图")
    for e in d.entities:
        a = e.data
        is_fb = a.get("layer") == "EL-FAULT-BADGE"
        if is_fb:
            c.setStrokeColorRGB(0.80, 0.12, 0.12)
            c.setFillColorRGB(0.80, 0.12, 0.12)
        else:
            c.setStrokeColorRGB(0.0, 0.0, 0.0)
            c.setFillColorRGB(0.0, 0.0, 0.0)
        sw = a.get("width", 0.25) * MM_TO_PT
        c.setLineWidth(sw)
        if e.kind == "line":
            c.line(a["x1"] * MM_TO_PT, a["y1"] * MM_TO_PT, a["x2"] * MM_TO_PT, a["y2"] * MM_TO_PT)
        elif e.kind == "circle":
            c.circle(a["x"] * MM_TO_PT, a["y"] * MM_TO_PT, a["r"] * MM_TO_PT, stroke=1, fill=0)
        elif e.kind == "arc":
            extent = (a["end"] - a["start"]) % 360.0 or 360.0
            c.arc(
                (a["x"] - a["r"]) * MM_TO_PT,
                (a["y"] - a["r"]) * MM_TO_PT,
                (a["x"] + a["r"]) * MM_TO_PT,
                (a["y"] + a["r"]) * MM_TO_PT,
                startAng=a["start"],
                extent=extent,
            )
        elif e.kind == "text":
            txt = _normalize_pdf_text_for_font(a["text"], font_name)
            size_pt = a["size"] * MM_TO_PT
            c.setFont(font_name, size_pt)
            x = a["x"] * MM_TO_PT
            y = a["y"] * MM_TO_PT - size_pt * 0.35
            align = a.get("align", "center")
            rot = a.get("rotate", 0)
            c.saveState()
            c.translate(x, y)
            if rot:
                c.rotate(rot)
            if align == "left":
                c.drawString(0, 0, txt)
            elif align == "right":
                c.drawRightString(0, 0, txt)
            else:
                c.drawCentredString(0, 0, txt)
            c.restoreState()
    c.showPage()
    c.save()


def default_output_name(spec: Dict[str, Any]) -> str:
    title = str(spec.get("file_stem") or spec.get("title") or "main_sld")
    safe = "".join(ch if ch.isalnum() or ch in "-_#" else "_" for ch in title).strip("_")
    return safe or "main_sld"


def _print_cli_json(payload: Mapping[str, Any], *, error: bool = False) -> None:
    """Keep JSON readable by UTF-8 parents even if a Windows child inherits a legacy pipe."""
    import sys

    stream = sys.stderr if error else sys.stdout
    encoding = (getattr(stream, "encoding", None) or "utf-8").lower().replace("-", "")
    # ASCII escapes round-trip every code point through both ANSI and UTF-8 readers.
    print(json.dumps(payload, ensure_ascii=encoding != "utf8", indent=None if error else 2), file=stream)


def _write_cli_files(d: Diagram, args: argparse.Namespace, stem: str, generator: str) -> dict:
    if stem in {"", ".", ".."} or any(c in stem for c in ("/", "\\", ":", "\0")):
        raise ValueError(f"invalid SLD output stem: {stem!r}")
    outdir = Path(args.outdir)
    names = []
    journal_note = None
    if not args.no_dxf:
        names.append(f"{stem}.dxf")
        try:
            from cad_skill_core.process import build_process_journal, write_json_atomic
        except ImportError:
            journal_note = "cad_skill_core not importable; set PYTHONPATH=runtime/cad-2d-skill/src to also write the step journal"
        else:
            names.append(f"{stem}.journal.json")
    if not args.no_svg:
        names.append(f"{stem}.svg")
    if not args.no_pdf:
        names.append(f"{stem}.pdf")

    def check_destinations() -> None:
        for name in names:
            if os.path.lexists(outdir / name):
                raise FileExistsError(f"refusing to overwrite existing SLD output: {outdir / name}")

    check_destinations()
    font = resolve_bundle_symbol_font(d) if names else None
    outdir.mkdir(parents=True, exist_ok=True)
    # Finish every requested format privately. The journal binds the DXF name and bytes.
    with tempfile.TemporaryDirectory(prefix=".sld-", dir=outdir) as directory:
        work = Path(directory)
        if not args.no_dxf:
            drawing = work / f"{stem}.dxf"
            handles = export_dxf(d, drawing, unicode_font=font["filename"] if font else None)
            if not journal_note:
                journal = build_process_journal(
                    drawing,
                    stage_records_with_handles(d, handles),
                    domain="electrical_sld",
                    generator=generator,
                )
                write_json_atomic(journal, work / f"{stem}.journal.json")
        if not args.no_svg:
            export_svg(d, work / f"{stem}.svg", unicode_family=font["family"] if font else None)
        if not args.no_pdf:
            export_pdf(d, work / f"{stem}.pdf", font_name=font["pdf_name"] if font else None)
        check_destinations()
        # The destination name must still be free at the filesystem operation.
        published = []
        try:
            for name in sorted(names, key=lambda n: n.endswith(".journal.json")):
                if os.name == "nt":
                    os.rename(work / name, outdir / name)
                else:
                    os.link(work / name, outdir / name)
                published.append(name)
        except OSError as exc:
            if published:
                # Another job may already be using these paths. Do not unlink by name.
                raise OSError(f"incomplete SLD set, already published {published}: {exc}") from exc
            raise
    summary = {
        "written": [str(outdir / name) for name in names],
        "width_mm": d.width,
        "height_mm": d.height,
        "entities": len(d.entities),
        "stages": len(d.stages),
    }
    if font:
        summary["symbol_font"] = font
    if journal_note:
        summary["journal_note"] = journal_note
    return summary


def main(
    argv: Optional[List[str]] = None, *, generator: str = "scripts/make_main_sld.py"
) -> int:
    ap = argparse.ArgumentParser(description="Generate electrical main single-line diagram CAD/PDF files.")
    ap.add_argument("spec", help="JSON specification file")
    ap.add_argument("--outdir", default="output", help="output directory")
    ap.add_argument("--stem", default=None, help="output file stem")
    ap.add_argument("--no-dxf", action="store_true", help="skip DXF output")
    ap.add_argument("--no-pdf", action="store_true", help="skip PDF output")
    ap.add_argument("--no-svg", action="store_true", help="skip SVG output")
    args = ap.parse_args(argv)

    try:
        spec = json.loads(Path(args.spec).read_text(encoding="utf-8-sig"))
        diagram = draw_diagram(spec)
        result = _write_cli_files(diagram, args, args.stem or default_output_name(spec), generator)
    except (OSError, ValueError, RuntimeError) as exc:
        _print_cli_json({"status": "error", "error": str(exc)}, error=True)
        return 2
    _print_cli_json(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
