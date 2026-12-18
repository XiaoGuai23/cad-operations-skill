"""Read-only modelspace frame evidence shared by both DXF template learners."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
import warnings

import ezdxf
from ezdxf import bbox
from ezdxf.units import conversion_factor

FRAME_ALIASES = ("FRAME", "BORDER", "TITLE", "TITLEBLOCK", "TK", "图框", "标题栏")
SHEET_DIMS = {
    "A0": (1189.0, 841.0),
    "A1": (841.0, 594.0),
    "A2": (594.0, 420.0),
    "A3": (420.0, 297.0),
    "A4": (297.0, 210.0),
}


@dataclass(frozen=True)
class SheetMeasurements:
    mm_per_unit: float | None
    extents_mm: tuple[float, float] | None = None
    sheet: str | None = None
    title_mm: tuple[float, float] | None = None
    margins_mm: tuple[float, float] | None = None

    def length_mm(self, value: float | None) -> float:
        """Unknown lengths do not pass either learner's positive size thresholds."""
        return float(value or 0) * (self.mm_per_unit or 0)


def _rectangles(space):
    """Only closed, axis-aligned frame rectangles can establish a paper format."""
    for entity in space:
        if entity.dxftype() != "LWPOLYLINE" or not entity.closed or entity.has_arc:
            continue
        layer = entity.dxf.layer.upper()
        if layer not in FRAME_ALIASES and layer != "0":
            continue
        normal = entity.dxf.extrusion
        if len(entity) != 4 or normal.x or normal.y or abs(normal.z) != 1:
            continue
        points = [(p.x, p.y) for p in entity.vertices_in_wcs()]
        if len(set(points)) != 4:
            continue
        xs, ys = {x for x, _ in points}, {y for _, y in points}
        if len(xs) != 2 or len(ys) != 2:
            continue
        if any(x != u and y != v for (x, y), (u, v) in zip(points, points[1:] + points[:1])):
            continue
        yield layer, (min(xs), min(ys), max(xs), max(ys))


def _sheet(width, height, tolerance=35.0):
    long, short = max(width, height), min(width, height)
    return next((name for name, (w, h) in SHEET_DIMS.items()
                 if abs(long - w) + abs(short - h) <= tolerance), None)


def measure_sheet(doc: ezdxf.document.Drawing) -> SheetMeasurements:
    code = doc.header.get("$INSUNITS", 0)
    try:
        if not isinstance(code, int) or code <= 0:
            raise ValueError("No drawing length unit")
        factor = conversion_factor(code, ezdxf.units.MM)
    except (TypeError, ValueError, IndexError):
        warnings.warn(f"Unknown $INSUNITS={code}. Keeping default sheet and length settings.", stacklevel=2)
        return SheetMeasurements(None)

    space = doc.modelspace()
    bounds = bbox.extents(space)
    if not bounds.has_data:
        return SheetMeasurements(factor)
    w, h = bounds.size.x, bounds.size.y
    if not (isfinite(w) and isfinite(h) and w > 0 and h > 0):
        return SheetMeasurements(factor)

    frames = []
    paper = False
    for layer, rect in _rectangles(space):
        x0, y0, x1, y1 = rect
        if layer != "0":
            frames.append(rect)
        elif abs(x1 - x0 - w) + abs(y1 - y0 - h) <= 1e-7:
            paper = True
    # A paper rectangle on layer 0 needs an independent named inner frame.
    framed = any(
        (abs(x1 - x0 - w) + abs(y1 - y0 - h) <= 1e-7)
        or (paper and x1 - x0 >= 0.8 * w and y1 - y0 >= 0.8 * h)
        for x0, y0, x1, y1 in frames
    )
    # Some older exporters left the default metre header on millimetre sheets.
    # A drawing/model of similar dimensions is insufficient to override the unit.
    if framed and code == ezdxf.units.M and _sheet(w, h, tolerance=1e-7):
        warnings.warn(
            "$INSUNITS=6 conflicts with an exact ISO frame in millimetres. "
            "Assuming millimetres for this template. Verify the drawing units.",
            stacklevel=2,
        )
        factor = 1.0
    width, height = w * factor, h * factor
    extents = (round(width, 2), round(height, 2))
    sheet = _sheet(width, height) if framed else None
    if sheet is None:
        return SheetMeasurements(factor, extents)

    titles, margins = [], []
    for x0, y0, x1, y1 in frames:
        fw, fh = (x1 - x0) * factor, (y1 - y0) * factor
        left = (x0 - bounds.extmin.x) * factor
        bottom = (y0 - bounds.extmin.y) * factor
        right = (bounds.extmax.x - x1) * factor
        if fw >= 0.8 * width and fh >= 0.8 * height:
            if left > 0 and bottom > 0:
                margins.append((round(left, 1), round(bottom, 1)))
        elif (80 <= fw <= 0.65 * width and 16 <= fh <= 0.45 * height
              and right <= 35 and bottom <= 35):
            titles.append((round(fw, 2), round(fh, 2)))
    # An individual title cell may precede the enclosing rectangle in the DXF.
    title = max(titles, key=lambda box: box[0] * box[1], default=None)
    return SheetMeasurements(factor, extents, sheet, title, min(margins, default=None))
