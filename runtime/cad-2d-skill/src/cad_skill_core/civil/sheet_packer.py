"""Declarative GB/T 50001 A3/A2/A1/A0 ViewBox auto-packer for Civil & Bridge CAD sheets.

Deterministically selects standard Chinese engineering scales:
``1:10, 1:20, 1:25, 1:50, 1:75, 1:100, 1:150, 1:200, 1:250, 1:300, 1:400, 1:500, 1:1000``
and solves non-overlapping 2D viewport origins strictly inside the usable inner border
while avoiding the bottom-right ``titleblock_zone`` and any additional reserved zones.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
import heapq
import math
from typing import Any, Literal

from .symbols import SHEET_SIZES_MM, ViewBox as SymbolViewBox

STANDARD_GB_SCALES: tuple[int, ...] = (
    10,
    20,
    25,
    50,
    75,
    100,
    150,
    200,
    250,
    300,
    400,
    500,
    1000,
)
STANDARD_GB_SCALE_SET: frozenset[int] = frozenset(STANDARD_GB_SCALES)

_UNIT_TO_MM: dict[str, float] = {
    "mm": 1.0,
    "cm": 10.0,
    "m": 1000.0,
}

AnchorHint = Literal[
    "auto",
    "top",
    "bottom",
    "left",
    "right",
    "center",
    "top_left",
    "top_right",
    "bottom_left",
    "bottom_center",
    "bottom_right",
]


def parse_scale_denom(raw_scale: int | float | str) -> float:
    """Normalize ``"1:200"``, ``200``, or ``0.005`` into positive scale denominator ``200.0``."""
    if isinstance(raw_scale, bool):
        raise ValueError(f"invalid boolean scale {raw_scale!r}")
    if isinstance(raw_scale, str):
        s = raw_scale.strip()
        if not s:
            raise ValueError("empty scale string")
        if ":" in s:
            num_s, den_s = s.split(":", 1)
            num_v = float(num_s.strip())
            den_v = float(den_s.strip())
            if not (math.isfinite(num_v) and math.isfinite(den_v) and num_v > 0.0 and den_v > 0.0):
                raise ValueError(f"invalid ratio scale {raw_scale!r}")
            return den_v / num_v
        val = float(s)
    else:
        val = float(raw_scale)

    if not math.isfinite(val) or val <= 0.0:
        raise ValueError(f"scale must be finite positive, got {raw_scale!r}")
    if val < 1.0:
        return round(1.0 / val, 6)
    return val


def format_gb_scale_label(scale_denom: int | float) -> str:
    """Format denominator ``200`` -> ``"1:200"``."""
    denom_f = float(scale_denom)
    if abs(denom_f - round(denom_f)) <= 1e-6:
        return f"1:{int(round(denom_f))}"
    return f"1:{denom_f:g}"


@dataclass(frozen=True, slots=True)
class ViewBox:
    """Declarative world-coordinate view specification for sheet auto-packing.

    Parameters
    ----------
    name:
        Unique view identifier on the sheet (e.g. ``"elevation_main"``).
    world_width:
        Physical width of the view geometry in ``real_unit`` (default ``"mm"``).
    world_height:
        Physical height of the view geometry in ``real_unit`` (default ``"mm"``).
    preferred_scales:
        Optional preferred scale denominators or ``"1:S"`` strings. Candidate scales are
        resolved deterministically against ``STANDARD_GB_SCALES``.
    margin_mm:
        Minimum required clearance (mm on paper) around this view's viewport box.
    min_scale:
        Smallest allowable scale (largest denominator, e.g. ``1000``, ``"1:1000"``, or ``0.001``).
    max_scale:
        Largest allowable scale (smallest denominator, e.g. ``10`` or ``"1:10"``).
    real_unit:
        World coordinate unit (``"mm"``, ``"cm"``, or ``"m"``).
    world_bounds:
        Optional explicit ``(wx0, wy0, wx1, wy1)`` in ``real_unit`` defining where world ``(0, 0)``
        sits relative to the view's bounding box. Defaults to centered ``(-W/2, -H/2, +W/2, +H/2)``.
    annotation_pad_mm:
        Extra paper space ``(left, bottom, right, top)`` in mm reserved inside the viewport for
        dimension chains, axis bubbles, callout shelves, and view captions.
    anchor_hint:
        Deterministic placement preference within available free space.
    title:
        Optional human-readable view title prefix (e.g. ``"桥型立面图"``).
    allow_non_gb_preferred:
        When True, explicitly supplied non-GB scales in ``preferred_scales`` are permitted
        (used only for strict legacy compatibility when requested). Defaults to ``False``.
    """

    name: str
    world_width: float
    world_height: float
    preferred_scales: Sequence[int | float | str] | None = None
    margin_mm: float = 8.0
    min_scale: int | float | str | None = None
    max_scale: int | float | str | None = None
    real_unit: Literal["mm", "cm", "m"] = "mm"
    world_bounds: tuple[float, float, float, float] | None = None
    annotation_pad_mm: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    anchor_hint: AnchorHint = "auto"
    title: str = ""
    allow_non_gb_preferred: bool = False

    def __post_init__(self) -> None:
        if not str(self.name).strip():
            raise ValueError("ViewBox.name must be non-empty")
        if not (math.isfinite(self.world_width) and self.world_width > 0.0):
            raise ValueError(f"ViewBox({self.name!r}): world_width must be > 0, got {self.world_width!r}")
        if not (math.isfinite(self.world_height) and self.world_height > 0.0):
            raise ValueError(f"ViewBox({self.name!r}): world_height must be > 0, got {self.world_height!r}")
        if not (math.isfinite(self.margin_mm) and self.margin_mm >= 0.0):
            raise ValueError(f"ViewBox({self.name!r}): margin_mm must be >= 0, got {self.margin_mm!r}")
        if self.real_unit not in _UNIT_TO_MM:
            raise ValueError(f"ViewBox({self.name!r}): unsupported real_unit {self.real_unit!r}")
        if len(self.annotation_pad_mm) != 4 or any(
            (not math.isfinite(v) or v < 0.0) for v in self.annotation_pad_mm
        ):
            raise ValueError(f"ViewBox({self.name!r}): annotation_pad_mm must be 4 non-negative floats")

    @property
    def view_id(self) -> str:
        return self.name

    @property
    def world_width_mm(self) -> float:
        return float(self.world_width) * _UNIT_TO_MM[self.real_unit]

    @property
    def world_height_mm(self) -> float:
        return float(self.world_height) * _UNIT_TO_MM[self.real_unit]

    def resolved_world_bounds(self) -> tuple[float, float, float, float]:
        if self.world_bounds is not None:
            wx0, wy0, wx1, wy1 = (float(v) for v in self.world_bounds)
            return (min(wx0, wx1), min(wy0, wy1), max(wx0, wx1), max(wy0, wy1))
        hw = 0.5 * float(self.world_width)
        hh = 0.5 * float(self.world_height)
        return (-hw, -hh, hw, hh)

    def candidate_scale_denoms(self) -> list[float]:
        """Return ordered candidate GB scale denominators (most detailed / smallest denom first)."""
        max_denom = parse_scale_denom(self.min_scale) if self.min_scale is not None else float(STANDARD_GB_SCALES[-1])
        min_denom = parse_scale_denom(self.max_scale) if self.max_scale is not None else float(STANDARD_GB_SCALES[0])
        if min_denom > max_denom + 1e-6:
            min_denom, max_denom = max_denom, min_denom

        ordered: list[float] = []
        seen: set[float] = set()

        def _push(d: float) -> None:
            d_key = round(float(d), 4)
            if d_key < min_denom - 1e-6 or d_key > max_denom + 1e-6:
                return
            if not self.allow_non_gb_preferred:
                if abs(d_key - round(d_key)) > 1e-6 or int(round(d_key)) not in STANDARD_GB_SCALE_SET:
                    return
            if d_key not in seen:
                seen.add(d_key)
                ordered.append(d_key)

        if self.preferred_scales is not None:
            prefs = [parse_scale_denom(s) for s in self.preferred_scales]
            for p in prefs:
                if self.allow_non_gb_preferred:
                    _push(p)
                elif abs(p - round(p)) <= 1e-6 and int(round(p)) in STANDARD_GB_SCALE_SET:
                    _push(float(int(round(p))))
                else:
                    # Snap non-GB preference up to the nearest valid GB denominator >= p
                    for gb_s in STANDARD_GB_SCALES:
                        if gb_s >= p - 1e-6:
                            _push(float(gb_s))
                            break
            # Also allow stepping to larger GB denominators up to max_denom if preferred scales overflow!
            min_pref = min(prefs) if prefs else min_denom
            for gb_s in STANDARD_GB_SCALES:
                if gb_s >= min_pref - 1e-6:
                    _push(float(gb_s))
        else:
            for gb_s in STANDARD_GB_SCALES:
                _push(float(gb_s))

        return ordered


@dataclass(frozen=True, slots=True)
class PackedView:
    """Solved paper placement & GB engineering scale for one ``ViewBox``."""

    name: str
    scale_denom: float
    scale_label: str
    real_unit: Literal["mm", "cm", "m"]
    origin_x: float
    origin_y: float
    margin_mm: float
    geom_bbox_mm: tuple[float, float, float, float]
    viewport_bbox_mm: tuple[float, float, float, float]
    padded_bbox_mm: tuple[float, float, float, float]
    title: str = ""

    @property
    def scale_ratio(self) -> float:
        return 1.0 / float(self.scale_denom)

    @property
    def paper_width_mm(self) -> float:
        return round(self.viewport_bbox_mm[2] - self.viewport_bbox_mm[0], 4)

    @property
    def paper_height_mm(self) -> float:
        return round(self.viewport_bbox_mm[3] - self.viewport_bbox_mm[1], 4)

    @property
    def formatted_title(self) -> str:
        if self.title:
            return f"{self.title} ({self.scale_label})"
        return f"{self.name} ({self.scale_label})"

    def to_symbol_viewbox(self) -> SymbolViewBox:
        """Convert to ``civil.symbols.ViewBox`` ready for drawing & XDATA registration."""
        return SymbolViewBox(
            view_id=self.name,
            origin_x=self.origin_x,
            origin_y=self.origin_y,
            scale_denom=self.scale_denom,
            real_unit=self.real_unit,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "scale_denom": int(round(self.scale_denom))
            if abs(self.scale_denom - round(self.scale_denom)) <= 1e-6
            else round(self.scale_denom, 4),
            "scale_ratio": round(self.scale_ratio, 8),
            "scale_label": self.scale_label,
            "real_unit": self.real_unit,
            "origin_x": round(self.origin_x, 4),
            "origin_y": round(self.origin_y, 4),
            "margin_mm": round(self.margin_mm, 3),
            "paper_width_mm": self.paper_width_mm,
            "paper_height_mm": self.paper_height_mm,
            "geom_bbox_mm": [round(v, 4) for v in self.geom_bbox_mm],
            "viewport_bbox_mm": [round(v, 4) for v in self.viewport_bbox_mm],
            "padded_bbox_mm": [round(v, 4) for v in self.padded_bbox_mm],
            "title": self.title,
            "formatted_title": self.formatted_title,
        }


@dataclass(frozen=True, slots=True)
class PackedSheetPlan:
    """Verified collision-free multi-view packing plan on an A3/A2/A1/A0 sheet."""

    sheet_size: str
    sheet_width_mm: float
    sheet_height_mm: float
    inner_border_mm: tuple[float, float, float, float]
    usable_area_mm: tuple[float, float, float, float]
    titleblock_zone_mm: tuple[float, float, float, float]
    reserved_zones_mm: tuple[tuple[float, float, float, float], ...]
    views: tuple[PackedView, ...]
    scale_label: str
    utilization_ratio: float
    overflow_count: int = 0
    collision_count: int = 0
    views_by_name: dict[str, PackedView] = field(default_factory=dict)

    @property
    def placements(self) -> tuple[PackedView, ...]:
        return self.views

    def get_view(self, name: str) -> PackedView:
        return self.views_by_name[name]

    def __getitem__(self, key: str) -> Any:
        if key in self.views_by_name:
            return self.views_by_name[key]
        return self.to_dict()[key]

    def __iter__(self) -> Iterator[PackedView]:
        return iter(self.views)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "cad-sheet-pack-plan/v1",
            "sheet_size": self.sheet_size,
            "sheet_width_mm": self.sheet_width_mm,
            "sheet_height_mm": self.sheet_height_mm,
            "inner_border_mm": [round(v, 4) for v in self.inner_border_mm],
            "usable_area_mm": [round(v, 4) for v in self.usable_area_mm],
            "titleblock_zone_mm": [round(v, 4) for v in self.titleblock_zone_mm],
            "reserved_zones_mm": [[round(v, 4) for v in rz] for rz in self.reserved_zones_mm],
            "scale_label": self.scale_label,
            "utilization_ratio": round(self.utilization_ratio, 4),
            "overflow_count": self.overflow_count,
            "collision_count": self.collision_count,
            "views": [v.to_dict() for v in self.views],
        }


def _rect_intersects_open(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    eps: float = 1e-6,
) -> bool:
    return (
        a[2] - a[0] > eps
        and a[3] - a[1] > eps
        and b[2] - b[0] > eps
        and b[3] - b[1] > eps
        and not (
            b[2] <= a[0] + eps
            or b[0] >= a[2] - eps
            or b[3] <= a[1] + eps
            or b[1] >= a[3] - eps
        )
    )


def _subtract_obstacle_from_free_rects(
    free_rects: list[tuple[float, float, float, float]],
    obs: tuple[float, float, float, float],
    eps: float = 1e-6,
) -> list[tuple[float, float, float, float]]:
    """Exact Maximal-Rectangles subtraction of ``obs`` from ``free_rects``."""
    ox0, oy0, ox1, oy1 = obs
    if ox1 - ox0 <= eps or oy1 - oy0 <= eps or not free_rects:
        return free_rects

    untouched: list[tuple[float, float, float, float]] = []
    splits: list[tuple[float, float, float, float]] = []
    for r in free_rects:
        fx0, fy0, fx1, fy1 = r
        if fx1 - fx0 <= eps or fy1 - fy0 <= eps:
            continue
        if ox1 <= fx0 + eps or ox0 >= fx1 - eps or oy1 <= fy0 + eps or oy0 >= fy1 - eps:
            untouched.append(r)
            continue
        if ox0 > fx0 + eps:
            splits.append((fx0, fy0, ox0, fy1))
        if ox1 < fx1 - eps:
            splits.append((ox1, fy0, fx1, fy1))
        if oy0 > fy0 + eps:
            splits.append((fx0, fy0, fx1, oy0))
        if oy1 < fy1 - eps:
            splits.append((fx0, oy1, fx1, fy1))

    if not splits:
        return untouched if len(untouched) != len(free_rects) else free_rects

    # Incremental dominance pruning:
    # Non-intersecting `untouched` free rectangles are already mutually undominated and can never be enclosed by
    # a strict sub-rectangle of an obstacle-split rectangle; only newly split rectangles need containment checks!
    splits.sort(key=lambda rect: -((rect[2] - rect[0]) * (rect[3] - rect[1])))
    use_x0_break = len(untouched) > 8
    untouched_check = sorted(untouched, key=lambda rect: rect[0]) if use_x0_break else untouched

    kept_splits: list[tuple[float, float, float, float]] = []
    for s in splits:
        ax0, ay0, ax1, ay1 = s
        ax0_e = ax0 + eps
        ay0_e = ay0 + eps
        ax1_e = ax1 - eps
        ay1_e = ay1 - eps
        dominated = False
        for bx0, by0, bx1, by1 in kept_splits:
            if bx0 <= ax0_e and by0 <= ay0_e and bx1 >= ax1_e and by1 >= ay1_e:
                dominated = True
                break
        if not dominated:
            for bx0, by0, bx1, by1 in untouched_check:
                if use_x0_break and bx0 > ax0_e:
                    break
                if bx0 <= ax0_e and by0 <= ay0_e and bx1 >= ax1_e and by1 >= ay1_e:
                    dominated = True
                    break
        if not dominated:
            kept_splits.append(s)

    if kept_splits:
        untouched.extend(kept_splits)
    return untouched


def _resolve_titleblock_zone(
    raw_tb: Any,
    inner_border: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    ix0, iy0, ix1, iy1 = inner_border
    if raw_tb is None:
        tb_w = min(180.0, 0.55 * (ix1 - ix0))
        tb_h = min(36.0, 0.25 * (iy1 - iy0))
        return (ix1 - tb_w, iy0, ix1, iy0 + tb_h)
    if isinstance(raw_tb, Mapping):
        if {"x0", "y0", "x1", "y1"} <= set(raw_tb):
            return (float(raw_tb["x0"]), float(raw_tb["y0"]), float(raw_tb["x1"]), float(raw_tb["y1"]))
        if {"width", "height"} <= set(raw_tb) or {"w", "h"} <= set(raw_tb):
            tw = float(raw_tb.get("width", raw_tb.get("w", 180.0)))
            th = float(raw_tb.get("height", raw_tb.get("h", 36.0)))
            return (ix1 - tw, iy0, ix1, iy0 + th)
    if isinstance(raw_tb, Sequence) and not isinstance(raw_tb, (str, bytes)):
        vals = [float(v) for v in raw_tb]
        if len(vals) == 2:
            return (ix1 - vals[0], iy0, ix1, iy0 + vals[1])
        if len(vals) == 4:
            return (min(vals[0], vals[2]), min(vals[1], vals[3]), max(vals[0], vals[2]), max(vals[1], vals[3]))
    raise ValueError(f"unsupported titleblock_zone format: {raw_tb!r}")


def _choose_position_in_free_rects(
    free_rects: Sequence[tuple[float, float, float, float]],
    vw: float,
    vh: float,
    usable_rect: tuple[float, float, float, float],
    hint: AnchorHint,
) -> tuple[float, float] | None:
    """Pick deterministic ``(vx0, vy0)`` for a ``(vw, vh)`` viewport inside ``free_rects``."""
    ux0, uy0, ux1, uy1 = usable_rect
    uw = max(1.0, ux1 - ux0)
    uh = max(1.0, uy1 - uy0)
    eps = 1e-6

    best_score: tuple[float, float, float] | None = None
    best_xy: tuple[float, float] | None = None

    for fx0, fy0, fx1, fy1 in free_rects:
        fw = fx1 - fx0
        fh = fy1 - fy0
        if fw + eps < vw or fh + eps < vh:
            continue

        # Candidate X positions inside [fx0, fx1 - vw]
        x_left = fx0
        x_right = fx1 - vw
        x_center_usable = min(x_right, max(x_left, 0.5 * (ux0 + ux1) - 0.5 * vw))
        x_center_free = 0.5 * (fx0 + fx1 - vw)

        # Candidate Y positions inside [fy0, fy1 - vh]
        y_bot = fy0
        y_top = fy1 - vh
        y_center_free = 0.5 * (fy0 + fy1 - vh)

        if hint == "top":
            px = x_center_usable if fw >= 0.72 * uw else x_center_free
            py = y_top
            score = (-py, abs(px - x_center_usable), -(fw * fh))
        elif hint == "top_left":
            px, py = x_left, y_top
            score = (-py, px, -(fw * fh))
        elif hint == "top_right":
            px, py = x_right, y_top
            score = (-py, -px, -(fw * fh))
        elif hint == "bottom":
            px = x_center_usable
            py = y_bot
            score = (py, abs(px - x_center_usable), -(fw * fh))
        elif hint == "bottom_left":
            px, py = x_left, y_bot
            score = (py, px, -(fw * fh))
        elif hint == "bottom_center":
            px = x_center_free
            py = y_bot
            score = (py, abs(px - (ux0 + 0.42 * uw - 0.5 * vw)), -(fw * fh))
        elif hint == "bottom_right":
            px, py = x_right, y_bot
            score = (py, -px, -(fw * fh))
        elif hint == "left":
            px = x_left
            py = y_center_free if fh >= 0.75 * uh else y_top
            score = (px, -py, -(fw * fh))
        elif hint == "right":
            px = x_right
            py = y_top
            score = (-px, -py, -(fw * fh))
        elif hint == "center":
            px = x_center_usable
            py = min(y_top, max(y_bot, 0.5 * (uy0 + uy1) - 0.5 * vh))
            score = (
                math.hypot(px + 0.5 * vw - 0.5 * (ux0 + ux1), py + 0.5 * vh - 0.5 * (uy0 + uy1)),
                -py,
                px,
            )
        else:
            # "auto": wide banners (>= 62% of usable width) center horizontally near top; others pack top-left shelf
            if vw >= 0.62 * uw and fw >= 0.78 * uw:
                px = x_center_usable
            else:
                px = x_left
            py = y_top
            # Quantize Y shelf to 4 mm bands so side-by-side views align cleanly left-to-right
            shelf_band = round(py / 4.0)
            score = (-float(shelf_band), px, -py)

        if best_score is None or score < best_score:
            best_score = score
            best_xy = (px, py)

    return best_xy


def _try_pack_at_scales_once(
    views: Sequence[ViewBox],
    scales: Sequence[float],
    usable_rect: tuple[float, float, float, float],
    titleblock_zone: tuple[float, float, float, float],
    reserved_zones: Sequence[tuple[float, float, float, float]],
    border_margin_scale: float = 0.5,
    compact_mode: bool = False,
) -> tuple[list[PackedView] | None, int]:
    """Single-pass Maximal-Rectangles placement at fixed ``scales``."""
    ux0, uy0, ux1, uy1 = usable_rect
    placed_by_idx: dict[int, PackedView] = {}

    hint_priority = {
        "top": 0,
        "top_left": 1,
        "left": 1,
        "top_right": 2,
        "auto": 3,
        "center": 4,
        "bottom_left": 5,
        "bottom_center": 6,
        "bottom": 6,
        "right": 7,
        "bottom_right": 8,
    }

    vp_dims: list[tuple[float, float, tuple[float, float, float, float]]] = []
    vp_area_sum = 0.0
    for idx, vb in enumerate(views):
        sd = scales[idx]
        wb = vb.resolved_world_bounds()
        unit_mm = _UNIT_TO_MM[vb.real_unit]
        gw = (wb[2] - wb[0]) * unit_mm / sd
        gh = (wb[3] - wb[1]) * unit_mm / sd
        pl, pb, pr, pt = vb.annotation_pad_mm
        vw_i, vh_i = gw + pl + pr, gh + pb + pt
        vp_dims.append((vw_i, vh_i, wb))
        vp_area_sum += vw_i * vh_i

    tb_ix = max(0.0, min(ux1, titleblock_zone[2]) - max(ux0, titleblock_zone[0]))
    tb_iy = max(0.0, min(uy1, titleblock_zone[3]) - max(uy0, titleblock_zone[1]))
    max_avail_area = (ux1 - ux0) * (uy1 - uy0) - tb_ix * tb_iy
    if vp_area_sum > max_avail_area + 1e-4:
        return None, 0

    margin_keys: list[float] = []
    rem_by_margin: dict[float, int] = {}
    for vb in views:
        mk = round(float(vb.margin_mm), 6)
        if mk not in rem_by_margin:
            rem_by_margin[mk] = 1
        else:
            rem_by_margin[mk] += 1
        margin_keys.append(mk)

    free_rects_by_margin: dict[float, list[tuple[float, float, float, float]]] | None = None
    if len(rem_by_margin) <= 12:
        free_rects_by_margin = {}
        for mk in rem_by_margin:
            b0 = mk * border_margin_scale
            av0 = (ux0 + b0, uy0 + b0, ux1 - b0, uy1 - b0)
            if av0[2] <= av0[0] or av0[3] <= av0[1]:
                return None, 0
            fr0 = _subtract_obstacle_from_free_rects(
                [av0],
                (titleblock_zone[0] - mk, titleblock_zone[1] - mk, titleblock_zone[2] + mk, titleblock_zone[3] + mk),
            )
            for rz in reserved_zones:
                fr0 = _subtract_obstacle_from_free_rects(
                    fr0,
                    (rz[0] - mk, rz[1] - mk, rz[2] + mk, rz[3] + mk),
                )
            free_rects_by_margin[mk] = fr0

    if compact_mode:
        order = sorted(
            range(len(views)),
            key=lambda i: (
                -max(vp_dims[i][0], vp_dims[i][1]),
                -(vp_dims[i][0] * vp_dims[i][1]),
                i,
            ),
        )
    else:
        order = sorted(
            range(len(views)),
            key=lambda i: (
                hint_priority.get(views[i].anchor_hint, 3),
                -(vp_dims[i][0] * vp_dims[i][1]),
                i,
            ),
        )

    placed_raw: list[tuple[int, float, float, float, float, float]] = []
    for idx in order:
        vb = views[idx]
        vw, vh, _wb = vp_dims[idx]
        m_cur = float(vb.margin_mm)
        mk_cur = margin_keys[idx]
        b_pad = m_cur * border_margin_scale

        avail_w = (ux1 - b_pad) - (ux0 + b_pad)
        avail_h = (uy1 - b_pad) - (uy0 + b_pad)
        if avail_w + 1e-6 < vw or avail_h + 1e-6 < vh:
            return None, idx

        if free_rects_by_margin is not None:
            free_rects = free_rects_by_margin[mk_cur]
        else:
            free_rects = [(ux0 + b_pad, uy0 + b_pad, ux1 - b_pad, uy1 - b_pad)]
            tb_obs = (
                titleblock_zone[0] - m_cur,
                titleblock_zone[1] - m_cur,
                titleblock_zone[2] + m_cur,
                titleblock_zone[3] + m_cur,
            )
            free_rects = _subtract_obstacle_from_free_rects(free_rects, tb_obs)
            for rz in reserved_zones:
                rz_obs = (rz[0] - m_cur, rz[1] - m_cur, rz[2] + m_cur, rz[3] + m_cur)
                free_rects = _subtract_obstacle_from_free_rects(free_rects, rz_obs)

            for _p_idx, pvx0, pvy0, pvx1, pvy1, pm_prev in placed_raw:
                pair_gap = m_cur if m_cur >= pm_prev else pm_prev
                obs_pv = (
                    pvx0 - pair_gap,
                    pvy0 - pair_gap,
                    pvx1 + pair_gap,
                    pvy1 + pair_gap,
                )
                free_rects = _subtract_obstacle_from_free_rects(free_rects, obs_pv)

        eff_hint: AnchorHint = "top_left" if (compact_mode and vb.anchor_hint == "auto") else vb.anchor_hint
        pos = _choose_position_in_free_rects(free_rects, vw, vh, usable_rect, eff_hint)
        if pos is None and compact_mode and eff_hint != "top_left":
            pos = _choose_position_in_free_rects(free_rects, vw, vh, usable_rect, "top_left")
        if pos is None:
            return None, idx

        vx0, vy0 = pos
        vx1, vy1 = vx0 + vw, vy0 + vh
        placed_raw.append((idx, vx0, vy0, vx1, vy1, m_cur))
        if free_rects_by_margin is not None:
            rem_left = rem_by_margin[mk_cur] - 1
            if rem_left <= 0:
                rem_by_margin.pop(mk_cur, None)
                free_rects_by_margin.pop(mk_cur, None)
            else:
                rem_by_margin[mk_cur] = rem_left
            for mk_rem in tuple(free_rects_by_margin):
                pair_gap = mk_rem if mk_rem >= m_cur else m_cur
                free_rects_by_margin[mk_rem] = _subtract_obstacle_from_free_rects(
                    free_rects_by_margin[mk_rem],
                    (vx0 - pair_gap, vy0 - pair_gap, vx1 + pair_gap, vy1 + pair_gap),
                )

    # Wrap Lightweight 4-tuple placements into PackedView objects only once all views succeed
    out_views: list[PackedView | None] = [None] * len(views)
    for idx, vx0, vy0, vx1, vy1, m_cur in placed_raw:
        vb = views[idx]
        sd = scales[idx]
        _vw, _vh, wb = vp_dims[idx]
        pl, pb, pr, pt = vb.annotation_pad_mm
        gx0 = vx0 + pl
        gy0 = vy0 + pb
        gx1 = vx1 - pr
        gy1 = vy1 - pt
        paper_per_real = _UNIT_TO_MM[vb.real_unit] / sd
        origin_x = gx0 - wb[0] * paper_per_real
        origin_y = gy0 - wb[1] * paper_per_real
        half_m = 0.5 * m_cur
        out_views[idx] = PackedView(
            name=vb.name,
            scale_denom=sd,
            scale_label=format_gb_scale_label(sd),
            real_unit=vb.real_unit,
            origin_x=origin_x,
            origin_y=origin_y,
            margin_mm=m_cur,
            geom_bbox_mm=(gx0, gy0, gx1, gy1),
            viewport_bbox_mm=(vx0, vy0, vx1, vy1),
            padded_bbox_mm=(vx0 - half_m, vy0 - half_m, vx1 + half_m, vy1 + half_m),
            title=vb.title,
        )

    return [pv for pv in out_views if pv is not None], -1


def _try_pack_at_scales(
    views: Sequence[ViewBox],
    scales: Sequence[float],
    usable_rect: tuple[float, float, float, float],
    titleblock_zone: tuple[float, float, float, float],
    reserved_zones: Sequence[tuple[float, float, float, float]],
    border_margin_scale: float = 0.5,
) -> tuple[list[PackedView] | None, int]:
    """Attempt to pack all ``views`` at fixed ``scales``.

    Returns ``(packed_views_in_input_order, -1)`` on success, or ``(None, failed_view_index)``.
    """
    modes = (True, False) if len(views) >= 6 else ((False, True) if len(views) >= 2 else (False,))
    last_fail = -1
    for cmp_flag in modes:
        packed, fail_idx = _try_pack_at_scales_once(
            views,
            scales,
            usable_rect,
            titleblock_zone,
            reserved_zones,
            border_margin_scale=border_margin_scale,
            compact_mode=cmp_flag,
        )
        if packed is not None:
            return packed, -1
        last_fail = fail_idx
    return None, last_fail


def verify_packed_sheet_plan(plan: PackedSheetPlan, *, tol_mm: float = 1e-4) -> dict[str, Any]:
    """Verify zero inner-border overflow, zero titleblock intrusion, and zero view-vs-view collision."""
    ix0, iy0, ix1, iy1 = plan.inner_border_mm
    tb = plan.titleblock_zone_mm
    overflows: list[dict[str, Any]] = []
    collisions: list[dict[str, Any]] = []

    for pv in plan.views:
        vx0, vy0, vx1, vy1 = pv.viewport_bbox_mm
        if vx0 < ix0 - tol_mm or vy0 < iy0 - tol_mm or vx1 > ix1 + tol_mm or vy1 > iy1 + tol_mm:
            overflows.append({"view": pv.name, "kind": "INNER_BORDER_OVERFLOW", "bbox": list(pv.viewport_bbox_mm)})
        if _rect_intersects_open(pv.viewport_bbox_mm, tb, eps=tol_mm):
            overflows.append({"view": pv.name, "kind": "TITLEBLOCK_INTRUSION", "bbox": list(pv.viewport_bbox_mm)})
        for r_idx, rz in enumerate(plan.reserved_zones_mm):
            if _rect_intersects_open(pv.viewport_bbox_mm, rz, eps=tol_mm):
                overflows.append(
                    {"view": pv.name, "kind": f"RESERVED_ZONE_{r_idx}_INTRUSION", "bbox": list(pv.viewport_bbox_mm)}
                )

    n_v = len(plan.views)
    for i in range(n_v):
        vi = plan.views[i]
        for j in range(i + 1, n_v):
            vj = plan.views[j]
            if _rect_intersects_open(vi.viewport_bbox_mm, vj.viewport_bbox_mm, eps=tol_mm):
                collisions.append({"view_a": vi.name, "view_b": vj.name, "kind": "VIEWPORT_OVERLAP"})
            elif _rect_intersects_open(vi.padded_bbox_mm, vj.padded_bbox_mm, eps=tol_mm):
                collisions.append({"view_a": vi.name, "view_b": vj.name, "kind": "MARGIN_BREACH"})

    return {
        "passed": len(overflows) == 0 and len(collisions) == 0,
        "overflow_count": len(overflows),
        "collision_count": len(collisions),
        "overflows": overflows,
        "collisions": collisions,
    }


def pack_sheet_views(
    sheet_size: str = "A3",
    titleblock_zone: tuple[float, float, float, float] | Sequence[float] | Mapping[str, Any] | None = None,
    views: Sequence[ViewBox | Mapping[str, Any]] = (),
    *,
    inner_border: tuple[float, float, float, float] | None = None,
    header_reserve_mm: float = 16.0,
    reserved_zones: Sequence[tuple[float, float, float, float]] = (),
    max_search_states: int = 1200,
) -> PackedSheetPlan:
    """Deterministically select standard GB scales & non-overlapping origins for ``views`` on ``sheet_size``.

    Guarantees:
      1. Every selected scale belongs to ``STANDARD_GB_SCALES`` (unless ``allow_non_gb_preferred=True``);
      2. Every viewport sits strictly inside ``inner_border`` (and below top header strip ``header_reserve_mm``);
      3. Every viewport avoids ``titleblock_zone`` and ``reserved_zones``;
      4. Zero view-vs-view collision with pairwise separation ``>= max(v_i.margin_mm, v_j.margin_mm)``.
    """
    size_key = str(sheet_size or "A3").strip().upper()
    if size_key not in SHEET_SIZES_MM:
        raise ValueError(f"unsupported sheet_size {sheet_size!r}; expected one of {sorted(SHEET_SIZES_MM)}")
    sheet_w, sheet_h = SHEET_SIZES_MM[size_key]

    if inner_border is not None:
        ix0, iy0, ix1, iy1 = (float(v) for v in inner_border)
    else:
        ml = 25.0 if size_key in {"A0", "A1", "A2"} else 15.0
        mo = 10.0
        ix0, iy0, ix1, iy1 = (ml, mo, sheet_w - mo, sheet_h - mo)

    usable_top = max(iy0 + 40.0, iy1 - max(0.0, float(header_reserve_mm)))
    usable_rect = (ix0, iy0, ix1, usable_top)
    tb_rect = _resolve_titleblock_zone(titleblock_zone, (ix0, iy0, ix1, iy1))
    res_rects = tuple(
        (min(float(r[0]), float(r[2])), min(float(r[1]), float(r[3])), max(float(r[0]), float(r[2])), max(float(r[1]), float(r[3])))
        for r in reserved_zones
    )

    typed_views: list[ViewBox] = []
    seen_names: set[str] = set()
    for idx_v, raw_v in enumerate(views):
        if isinstance(raw_v, ViewBox):
            vb = raw_v
        elif isinstance(raw_v, Mapping):
            vb = ViewBox(
                name=str(raw_v.get("name") or raw_v.get("view_id") or f"view_{idx_v + 1}"),
                world_width=float(raw_v["world_width"]),
                world_height=float(raw_v["world_height"]),
                preferred_scales=raw_v.get("preferred_scales"),
                margin_mm=float(raw_v.get("margin_mm", 8.0)),
                min_scale=raw_v.get("min_scale"),
                max_scale=raw_v.get("max_scale"),
                real_unit=raw_v.get("real_unit", "mm"),
                world_bounds=tuple(raw_v["world_bounds"]) if raw_v.get("world_bounds") is not None else None,
                annotation_pad_mm=tuple(raw_v.get("annotation_pad_mm", (0.0, 0.0, 0.0, 0.0))),
                anchor_hint=raw_v.get("anchor_hint", "auto"),
                title=str(raw_v.get("title", "")),
                allow_non_gb_preferred=bool(raw_v.get("allow_non_gb_preferred", False)),
            )
        else:
            raise TypeError(f"Expected ViewBox or Mapping, got {type(raw_v)!r}")
        if vb.name in seen_names:
            raise ValueError(f"Duplicate ViewBox name {vb.name!r}")
        seen_names.add(vb.name)
        typed_views.append(vb)

    if not typed_views:
        return PackedSheetPlan(
            sheet_size=size_key,
            sheet_width_mm=sheet_w,
            sheet_height_mm=sheet_h,
            inner_border_mm=(ix0, iy0, ix1, iy1),
            usable_area_mm=usable_rect,
            titleblock_zone_mm=tb_rect,
            reserved_zones_mm=res_rects,
            views=(),
            scale_label="无比例",
            utilization_ratio=0.0,
            views_by_name={},
        )

    uw = usable_rect[2] - usable_rect[0]
    uh = usable_rect[3] - usable_rect[1]

    # Pre-filter candidate scales per view to those whose single-view bbox fits inside usable_rect
    cands_per_view: list[list[float]] = []
    for vb in typed_views:
        raw_cands = vb.candidate_scale_denoms()
        wb = vb.resolved_world_bounds()
        unit_mm = _UNIT_TO_MM[vb.real_unit]
        pl, pb, pr, pt = vb.annotation_pad_mm
        b_pad = 0.5 * vb.margin_mm
        fit_cands = [
            sd
            for sd in raw_cands
            if ((wb[2] - wb[0]) * unit_mm / sd + pl + pr) <= (uw - 2.0 * b_pad + 1e-6)
            and ((wb[3] - wb[1]) * unit_mm / sd + pb + pt) <= (uh - 2.0 * b_pad + 1e-6)
        ]
        if not fit_cands:
            raise ValueError(
                f"VIEWBOX_OVERFLOW: view {vb.name!r} ({vb.world_width_mm:g}×{vb.world_height_mm:g} mm) "
                f"cannot fit inside {size_key} usable area ({uw:.1f}×{uh:.1f} mm) at candidate scales {raw_cands}"
            )
        cands_per_view.append(fit_cands)

    # Phase 1: Global lower-bound bisection over uniform / synchronized GB scale thresholds
    # Eliminates exponential multi-view state explosion on 8~16+ views (< 5 ms)!
    n_views = len(typed_views)
    start_state = tuple(0 for _ in typed_views)

    def _state_cost(st: tuple[int, ...]) -> tuple[float, int, tuple[int, ...]]:
        pen = 0.0
        for i, s_idx in enumerate(st):
            s0 = cands_per_view[i][0]
            sk = cands_per_view[i][s_idx]
            pen += s_idx + 0.35 * math.log(max(1.0, sk / s0))
        return (round(pen, 6), sum(st), st)

    eval_cache: dict[tuple[int, ...], tuple[list[PackedView] | None, int]] = {}
    states_explored = 0

    def _eval_state(st: tuple[int, ...]) -> tuple[list[PackedView] | None, int]:
        nonlocal states_explored
        cached = eval_cache.get(st)
        if cached is not None:
            return cached
        states_explored += 1
        cur_scales = [cands_per_view[i][st[i]] for i in range(n_views)]
        res = _try_pack_at_scales(
            typed_views,
            cur_scales,
            usable_rect=usable_rect,
            titleblock_zone=tb_rect,
            reserved_zones=res_rects,
        )
        eval_cache[st] = res
        return res

    solved_views: list[PackedView] | None = None
    best_state: tuple[int, ...] | None = None

    packed0, _ = _eval_state(start_state)
    if packed0 is not None:
        solved_views = packed0
        best_state = start_state
    else:
        # Construct monotonic global scale threshold states + synchronized step states
        uniq_thresholds = sorted({sd for cands in cands_per_view for sd in cands})
        anchor_states_set: set[tuple[int, ...]] = set()
        for s_th in uniq_thresholds:
            st_th = tuple(
                next(
                    (k for k, sd in enumerate(cands_per_view[i]) if sd >= s_th - 1e-6),
                    len(cands_per_view[i]) - 1,
                )
                for i in range(n_views)
            )
            if st_th != start_state:
                anchor_states_set.add(st_th)

        max_cand_len = max(len(c) for c in cands_per_view)
        for lvl in range(1, max_cand_len):
            st_lvl = tuple(min(lvl, len(cands_per_view[i]) - 1) for i in range(n_views))
            anchor_states_set.add(st_lvl)

        # Monotonic bisection chain over synchronized levels first (guarantees O(log K) upper bound!)
        sync_chain: list[tuple[int, ...]] = []
        for s_th in uniq_thresholds:
            st_th = tuple(
                next(
                    (k for k, sd in enumerate(cands_per_view[i]) if sd >= s_th - 1e-6),
                    len(cands_per_view[i]) - 1,
                )
                for i in range(n_views)
            )
            if not sync_chain or st_th != sync_chain[-1]:
                sync_chain.append(st_th)

        # Binary search on `sync_chain` for the tightest uniform/threshold GB scale feasible solution
        if sync_chain:
            hi_pk, _ = _eval_state(sync_chain[-1])
            if hi_pk is not None:
                lo_i, hi_i = 0, len(sync_chain) - 1
                solved_views = hi_pk
                best_state = sync_chain[-1]
                while lo_i < hi_i:
                    mid_i = (lo_i + hi_i) // 2
                    m_pk, _ = _eval_state(sync_chain[mid_i])
                    if m_pk is not None:
                        solved_views = m_pk
                        best_state = sync_chain[mid_i]
                        hi_i = mid_i
                    else:
                        lo_i = mid_i + 1

        # Also check synchronized index-step chain if uniform threshold didn't hit or has higher cost
        if solved_views is None:
            for st_a in sorted(anchor_states_set, key=_state_cost):
                pk_a, _ = _eval_state(st_a)
                if pk_a is not None:
                    solved_views = pk_a
                    best_state = st_a
                    break

        # Phase 2: Coordinate-descent local detail promotion (shrink scale_denom per view where space permits)
        if best_state is not None and solved_views is not None:
            cur_list = list(best_state)
            promo_order = sorted(
                range(n_views),
                key=lambda i: (-(typed_views[i].world_width_mm * typed_views[i].world_height_mm), i),
            )
            max_promo_sweeps = 1 if n_views >= 8 else 3
            promo_eval_cap = (states_explored + min(16, n_views + 4)) if n_views >= 8 else max_search_states
            sweeps_done = 0
            improved = True
            while improved and sweeps_done < max_promo_sweeps and states_explored < promo_eval_cap:
                sweeps_done += 1
                improved = False
                for i in promo_order:
                    if states_explored >= promo_eval_cap:
                        break
                    if cur_list[i] <= 0:
                        continue
                    lo_k, hi_k = 0, cur_list[i] - 1
                    best_k: int | None = None
                    best_pk_k: list[PackedView] | None = None
                    trial_1 = list(cur_list)
                    trial_1[i] = cur_list[i] - 1
                    pk_1, _ = _eval_state(tuple(trial_1))
                    if pk_1 is None:
                        continue
                    best_k = cur_list[i] - 1
                    best_pk_k = pk_1
                    hi_k = cur_list[i] - 2
                    while lo_k <= hi_k and states_explored < promo_eval_cap:
                        mid_k = (lo_k + hi_k) // 2
                        trial_m = list(cur_list)
                        trial_m[i] = mid_k
                        pk_m, _ = _eval_state(tuple(trial_m))
                        if pk_m is not None:
                            best_k = mid_k
                            best_pk_k = pk_m
                            hi_k = mid_k - 1
                        else:
                            lo_k = mid_k + 1
                    if best_k is not None and best_pk_k is not None:
                        cur_list[i] = best_k
                        best_state = tuple(cur_list)
                        solved_views = best_pk_k
                        improved = True

        # Phase 3: For small view counts (<= 4) or if still unsolved, run bounded A* pruned by `best_state` cost
        astar_budget = min(max_search_states, 96 if solved_views is not None else max_search_states)
        if (n_views <= 4 or solved_views is None) and states_explored < astar_budget:
            best_cost_bound = _state_cost(best_state) if best_state is not None else None
            pq: list[tuple[tuple[float, int, tuple[int, ...]], tuple[int, ...]]] = [
                (_state_cost(start_state), start_state)
            ]
            visited: set[tuple[int, ...]] = {start_state}

            while pq and states_explored < astar_budget:
                _, cur_st = heapq.heappop(pq)
                st_true_cost = _state_cost(cur_st)
                if best_cost_bound is not None and st_true_cost >= best_cost_bound:
                    continue
                packed, fail_idx = _eval_state(cur_st)
                if packed is not None:
                    solved_views = packed
                    best_state = cur_st
                    best_cost_bound = st_true_cost
                    break

                for i in range(n_views):
                    if cur_st[i] + 1 < len(cands_per_view[i]):
                        nxt_list = list(cur_st)
                        nxt_list[i] += 1
                        nxt_st = tuple(nxt_list)
                        if nxt_st not in visited:
                            visited.add(nxt_st)
                            nxt_true_cost = _state_cost(nxt_st)
                            if best_cost_bound is not None and nxt_true_cost >= best_cost_bound:
                                continue
                            prio_t = (
                                (nxt_true_cost[0] - 0.12, nxt_true_cost[1], nxt_true_cost[2])
                                if i == fail_idx
                                else nxt_true_cost
                            )
                            heapq.heappush(pq, (prio_t, nxt_st))

    if solved_views is None:
        raise ValueError(
            f"SHEET_PACK_INFEASIBLE: could not pack {len(typed_views)} views {[v.name for v in typed_views]} "
            f"onto {size_key} without overflow or collision within {states_explored} states"
        )

    # Deduplicated ordered scale_label across packed views
    uniq_labels: list[str] = []
    for pv in solved_views:
        if pv.scale_label not in uniq_labels:
            uniq_labels.append(pv.scale_label)
    combined_scale_label = " / ".join(uniq_labels)

    tb_area = max(0.0, tb_rect[2] - tb_rect[0]) * max(0.0, tb_rect[3] - tb_rect[1])
    net_avail_area = max(1.0, uw * uh - tb_area)
    vp_area_sum = sum(pv.paper_width_mm * pv.paper_height_mm for pv in solved_views)
    util_ratio = min(1.0, vp_area_sum / net_avail_area)

    plan = PackedSheetPlan(
        sheet_size=size_key,
        sheet_width_mm=sheet_w,
        sheet_height_mm=sheet_h,
        inner_border_mm=(ix0, iy0, ix1, iy1),
        usable_area_mm=usable_rect,
        titleblock_zone_mm=tb_rect,
        reserved_zones_mm=res_rects,
        views=tuple(solved_views),
        scale_label=combined_scale_label,
        utilization_ratio=util_ratio,
        overflow_count=0,
        collision_count=0,
        views_by_name={pv.name: pv for pv in solved_views},
    )
    check = verify_packed_sheet_plan(plan)
    if not check["passed"]:
        raise RuntimeError(f"Internal sheet packer invariant failed: {check}")
    return plan
