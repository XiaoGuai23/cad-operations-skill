"""Composable 2D Feature Graph (`cad-feature-graph/v1`) for Non-Standard Mechanical Parts.

Breaks free of fixed part-family templates while preserving GB/T orthographic
alignment (`长对正、高平齐、宽相等`), hidden-line/centerline projection, and
collision-free feature-bound dimensions:

`BaseProfile (polygon | rect | stadium)`
  -> `CornerModifier (fillet | chamfer)`
  -> `Cutouts (circle_hole | hole_grid | bolt_circle | rect_cutout | slot_cutout)`
  -> `Automatic 3-View Orthographic Projection (front, top, left) + Dimensions`
"""

from __future__ import annotations

from collections.abc import Callable
import json
from math import acos, atan2, cos, degrees, hypot, isfinite, pi, radians, sin, tan
import os
import re
from typing import Annotated, Any, Literal, Union
import urllib.request

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .entities import (
    ArcEntity,
    BulgeVertex,
    CircularEntity,
    ContourEntity,
    DrawingEntity,
    LineEntity,
    PolylineEntity,
)
from .parametric import (
    ParametricPartResult,
    RoundedRectangleParameters,
    rounded_rectangle,
    verify_orthographic_consistency,
)


class _StrictGraphModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ======================================================================
# 1. Base Outer Profiles
# ======================================================================


class RectProfile(_StrictGraphModel):
    kind: Literal["rect"] = "rect"
    width: float = Field(gt=0.0)
    height: float = Field(gt=0.0)
    origin: tuple[float, float] = (0.0, 0.0)


class PolygonProfile(_StrictGraphModel):
    kind: Literal["polygon"] = "polygon"
    vertices: list[tuple[float, float]] = Field(min_length=3)


class StadiumProfile(_StrictGraphModel):
    kind: Literal["stadium"] = "stadium"
    length: float = Field(gt=0.0)
    width: float = Field(gt=0.0)
    center: tuple[float, float] = (0.0, 0.0)


BaseProfileSpec = Annotated[
    Union[RectProfile, PolygonProfile, StadiumProfile],
    Field(discriminator="kind"),
]


# ======================================================================
# 2. Composable Subtractive & Corner Features
# ======================================================================


class CornerModifierFeature(_StrictGraphModel):
    op: Literal["corner_mod"] = "corner_mod"
    mode: Literal["fillet", "chamfer"] = "fillet"
    size: float = Field(gt=0.0)
    size2: float | None = Field(default=None, gt=0.0)
    vertex_indices: list[int] | None = None


class CircleHoleFeature(_StrictGraphModel):
    op: Literal["circle_hole"] = "circle_hole"
    center: tuple[float, float]
    diameter: float = Field(gt=0.0)
    through: bool = True
    depth_mm: float | None = Field(default=None, gt=0.0)

    @model_validator(mode="after")
    def _validate_blind_depth(self) -> CircleHoleFeature:
        if not self.through and self.depth_mm is None:
            raise ValueError("blind circle_hole requires explicit depth_mm")
        return self


class HoleGridFeature(_StrictGraphModel):
    op: Literal["hole_grid"] = "hole_grid"
    nx: int = Field(ge=1, le=20)
    ny: int = Field(ge=1, le=20)
    diameter: float = Field(gt=0.0)
    x0: float
    y0: float
    pitch_x: float = Field(ge=0.0)
    pitch_y: float = Field(ge=0.0)
    through: bool = True
    depth_mm: float | None = Field(default=None, gt=0.0)

    @model_validator(mode="after")
    def _validate_grid_blind_depth(self) -> HoleGridFeature:
        if not self.through and self.depth_mm is None:
            raise ValueError("blind hole_grid requires explicit depth_mm")
        return self


class BoltCircleFeature(_StrictGraphModel):
    op: Literal["bolt_circle"] = "bolt_circle"
    center: tuple[float, float] = (0.0, 0.0)
    pcd: float = Field(gt=0.0)
    count: int = Field(ge=2, le=64)
    hole_diameter: float = Field(gt=0.0)
    start_angle_deg: float = 0.0


class RectCutoutFeature(_StrictGraphModel):
    op: Literal["rect_cutout"] = "rect_cutout"
    center: tuple[float, float]
    width: float = Field(gt=0.0)
    height: float = Field(gt=0.0)
    corner_radius: float = Field(default=0.0, ge=0.0)


class SlotCutoutFeature(_StrictGraphModel):
    op: Literal["slot_cutout"] = "slot_cutout"
    center: tuple[float, float]
    length: float = Field(gt=0.0)
    width: float = Field(gt=0.0)
    angle_deg: float = 0.0


FeatureNode = Annotated[
    Union[
        CornerModifierFeature,
        CircleHoleFeature,
        HoleGridFeature,
        BoltCircleFeature,
        RectCutoutFeature,
        SlotCutoutFeature,
    ],
    Field(discriminator="op"),
]


class FeatureGraphSpec(_StrictGraphModel):
    schema_version: Literal["cad-feature-graph/v1"] = "cad-feature-graph/v1"
    name: str | None = None
    base_profile: BaseProfileSpec
    thickness_mm: float = Field(default=12.0, gt=0.0)
    views_mode: Literal["auto", "single", "two_view", "three_view"] = "auto"
    features: list[FeatureNode] = Field(default_factory=list)
    intent_expectations: list[dict[str, Any]] = Field(default_factory=list)


# ======================================================================
# 3. Exact Polygon / Corner / Slot Compilation Helpers
# ======================================================================


def _clean_polygon_vertices(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    cleaned: list[tuple[float, float]] = []
    for x, y in pts:
        if not (isfinite(x) and isfinite(y)):
            raise ValueError("polygon vertex coordinates must be finite")
        if cleaned and hypot(x - cleaned[-1][0], y - cleaned[-1][1]) <= 1e-6:
            continue
        cleaned.append((float(x), float(y)))
    if len(cleaned) >= 2 and hypot(cleaned[0][0] - cleaned[-1][0], cleaned[0][1] - cleaned[-1][1]) <= 1e-6:
        cleaned.pop()
    if len(cleaned) < 3:
        raise ValueError("polygon profile requires at least 3 distinct vertices")
    area2 = sum(
        cleaned[i][0] * cleaned[(i + 1) % len(cleaned)][1]
        - cleaned[(i + 1) % len(cleaned)][0] * cleaned[i][1]
        for i in range(len(cleaned))
    )
    if abs(area2) <= 1e-4:
        raise ValueError("polygon profile has zero area (collinear vertices)")
    return cleaned


def _build_outer_contour(
    base: BaseProfileSpec,
    corner_mods: list[CornerModifierFeature],
    source_id: str,
) -> tuple[list[DrawingEntity], list[float], list[float]]:
    """Build outer profile entities and return `(entities, crease_xs, crease_ys)`."""
    if isinstance(base, StadiumProfile):
        if base.length <= base.width:
            raise ValueError("stadium length must exceed width")
        r = base.width / 2.0
        half_flat = (base.length - base.width) / 2.0
        cx, cy = base.center
        ents: list[DrawingEntity] = [
            LineEntity(kind="line", layer="OUTLINE", start=(cx - half_flat, cy - r), end=(cx + half_flat, cy - r), source_id=source_id),
            LineEntity(kind="line", layer="OUTLINE", start=(cx - half_flat, cy + r), end=(cx + half_flat, cy + r), source_id=source_id),
            ArcEntity(kind="arc", layer="OUTLINE", center=(cx + half_flat, cy), radius=r, start_angle=-90.0, end_angle=90.0, source_id=source_id),
            ArcEntity(kind="arc", layer="OUTLINE", center=(cx - half_flat, cy), radius=r, start_angle=90.0, end_angle=270.0, source_id=source_id),
        ]
        return ents, [], []

    if isinstance(base, RectProfile):
        ox, oy = base.origin
        raw_verts = [
            (ox, oy),
            (ox + base.width, oy),
            (ox + base.width, oy + base.height),
            (ox, oy + base.height),
        ]
    else:
        raw_verts = _clean_polygon_vertices(base.vertices)

    n = len(raw_verts)
    mod_by_idx: dict[int, CornerModifierFeature] = {}
    for cm in corner_mods:
        targets = cm.vertex_indices if cm.vertex_indices is not None else list(range(n))
        for vi in targets:
            if 0 <= vi < n:
                mod_by_idx[vi] = cm

    # Interior step vertices create visible projection creases in top/left views
    xs_all = [v[0] for v in raw_verts]
    ys_all = [v[1] for v in raw_verts]
    min_vx, max_vx = min(xs_all), max(xs_all)
    min_vy, max_vy = min(ys_all), max(ys_all)
    crease_xs = sorted({round(x, 4) for x in xs_all if min_vx + 1e-3 < x < max_vx - 1e-3})
    crease_ys = sorted({round(y, 4) for y in ys_all if min_vy + 1e-3 < y < max_vy - 1e-3})

    if not mod_by_idx:
        return (
            [PolylineEntity(kind="polyline", layer="OUTLINE", vertices=raw_verts, closed=True, source_id=source_id)],
            crease_xs,
            crease_ys,
        )

    # Emit exact line + tangent arc / chamfer line segments around closed polygon
    trim_info: dict[int, tuple[tuple[float, float], tuple[float, float], DrawingEntity | None]] = {}
    for idx in range(n):
        cm = mod_by_idx.get(idx)
        curr_p = raw_verts[idx]
        if cm is None:
            trim_info[idx] = (curr_p, curr_p, None)
            continue
        prev_p = raw_verts[(idx - 1) % n]
        next_p = raw_verts[(idx + 1) % n]
        len_in = hypot(prev_p[0] - curr_p[0], prev_p[1] - curr_p[1])
        len_out = hypot(next_p[0] - curr_p[0], next_p[1] - curr_p[1])
        u_in = ((prev_p[0] - curr_p[0]) / len_in, (prev_p[1] - curr_p[1]) / len_in)
        u_out = ((next_p[0] - curr_p[0]) / len_out, (next_p[1] - curr_p[1]) / len_out)
        dot_u = max(-1.0, min(1.0, u_in[0] * u_out[0] + u_in[1] * u_out[1]))
        theta = acos(dot_u)
        if theta <= 1e-3 or abs(pi - theta) <= 1e-3:
            trim_info[idx] = (curr_p, curr_p, None)
            continue

        if cm.mode == "chamfer":
            d1 = cm.size
            d2 = cm.size2 if cm.size2 is not None else cm.size
            if d1 >= len_in * 0.48 or d2 >= len_out * 0.48:
                raise ValueError(f"chamfer size ({d1}x{d2}) exceeds half edge length at vertex {idx}")
            t_in = (curr_p[0] + u_in[0] * d1, curr_p[1] + u_in[1] * d1)
            t_out = (curr_p[0] + u_out[0] * d2, curr_p[1] + u_out[1] * d2)
            corner_ent: DrawingEntity = LineEntity(kind="line", layer="OUTLINE", start=t_in, end=t_out, source_id=source_id)
            trim_info[idx] = (t_in, t_out, corner_ent)
        else:
            rad = cm.size
            t_dist = rad / tan(theta / 2.0)
            if t_dist >= min(len_in, len_out) * 0.48:
                raise ValueError(f"fillet radius R{rad} exceeds half edge length at vertex {idx}")
            t_in = (curr_p[0] + u_in[0] * t_dist, curr_p[1] + u_in[1] * t_dist)
            t_out = (curr_p[0] + u_out[0] * t_dist, curr_p[1] + u_out[1] * t_dist)
            bx, by = u_in[0] + u_out[0], u_in[1] + u_out[1]
            blen = hypot(bx, by)
            c_dist = rad / sin(theta / 2.0)
            arc_cx = curr_p[0] + (bx / blen) * c_dist
            arc_cy = curr_p[1] + (by / blen) * c_dist
            a_in = degrees(atan2(t_in[1] - arc_cy, t_in[0] - arc_cx)) % 360.0
            a_out = degrees(atan2(t_out[1] - arc_cy, t_out[0] - arc_cx)) % 360.0
            ccw_sweep = (a_out - a_in) % 360.0
            sa, ea = (a_in, a_out) if ccw_sweep <= 180.0 + 1e-5 else (a_out, a_in)
            corner_ent = ArcEntity(
                kind="arc",
                layer="OUTLINE",
                center=(arc_cx, arc_cy),
                radius=rad,
                start_angle=sa,
                end_angle=ea,
                source_id=source_id,
            )
            trim_info[idx] = (t_in, t_out, corner_ent)

    built_ents: list[DrawingEntity] = []
    for idx in range(n):
        _, start_pt, corner_e = trim_info[idx]
        end_pt, _, _ = trim_info[(idx + 1) % n]
        if corner_e is not None:
            built_ents.append(corner_e)
        if hypot(end_pt[0] - start_pt[0], end_pt[1] - start_pt[1]) > 1e-5:
            built_ents.append(LineEntity(kind="line", layer="OUTLINE", start=start_pt, end=end_pt, source_id=source_id))
    return built_ents, crease_xs, crease_ys


def _outline_bounds(ents: list[DrawingEntity]) -> tuple[float, float, float, float]:
    xs: list[float] = []
    ys: list[float] = []
    for e in ents:
        if e.layer != "OUTLINE":
            continue
        if isinstance(e, LineEntity):
            xs.extend([e.start[0], e.end[0]])
            ys.extend([e.start[1], e.end[1]])
        elif isinstance(e, PolylineEntity):
            xs.extend(p[0] for p in e.vertices)
            ys.extend(p[1] for p in e.vertices)
        elif isinstance(e, CircularEntity):
            xs.extend([e.center[0] - e.radius, e.center[0] + e.radius])
            ys.extend([e.center[1] - e.radius, e.center[1] + e.radius])
        elif isinstance(e, ArcEntity):
            sa = radians(e.start_angle)
            ea = radians(e.end_angle)
            pts_a = [
                (e.center[0] + e.radius * cos(sa), e.center[1] + e.radius * sin(sa)),
                (e.center[0] + e.radius * cos(ea), e.center[1] + e.radius * sin(ea)),
            ]
            for card in (0.0, 90.0, 180.0, 270.0):
                sweep = (e.end_angle - e.start_angle) % 360.0
                rel = (card - e.start_angle) % 360.0
                if rel <= sweep + 1e-6:
                    cr = radians(card)
                    pts_a.append((e.center[0] + e.radius * cos(cr), e.center[1] + e.radius * sin(cr)))
            xs.extend(p[0] for p in pts_a)
            ys.extend(p[1] for p in pts_a)
        elif isinstance(e, ContourEntity):
            xs.extend(v.point[0] for v in e.vertices)
            ys.extend(v.point[1] for v in e.vertices)
    if not xs or not ys:
        raise ValueError("feature graph produced empty OUTLINE geometry")
    return min(xs), min(ys), max(xs), max(ys)


def _emit_slot_entities(
    slot: SlotCutoutFeature,
    source_id: str,
) -> tuple[list[DrawingEntity], tuple[float, float, float, float]]:
    if slot.length <= slot.width:
        raise ValueError(f"slot length ({slot.length}) must exceed slot width ({slot.width})")
    r = slot.width / 2.0
    half_flat = (slot.length - slot.width) / 2.0
    cx, cy = slot.center
    ang_rad = radians(slot.angle_deg)
    ca, sa = cos(ang_rad), sin(ang_rad)
    nx, ny = -sa, ca

    c1 = (cx - half_flat * ca, cy - half_flat * sa)
    c2 = (cx + half_flat * ca, cy + half_flat * sa)
    l1_a = (c1[0] - r * nx, c1[1] - r * ny)
    l1_b = (c2[0] - r * nx, c2[1] - r * ny)
    l2_a = (c1[0] + r * nx, c1[1] + r * ny)
    l2_b = (c2[0] + r * nx, c2[1] + r * ny)

    ents: list[DrawingEntity] = [
        LineEntity(kind="line", layer="OUTLINE", start=l1_a, end=l1_b, source_id=source_id),
        LineEntity(kind="line", layer="OUTLINE", start=l2_a, end=l2_b, source_id=source_id),
        ArcEntity(
            kind="arc",
            layer="OUTLINE",
            center=c2,
            radius=r,
            start_angle=(slot.angle_deg - 90.0) % 360.0,
            end_angle=(slot.angle_deg + 90.0) % 360.0,
            source_id=source_id,
        ),
        ArcEntity(
            kind="arc",
            layer="OUTLINE",
            center=c1,
            radius=r,
            start_angle=(slot.angle_deg + 90.0) % 360.0,
            end_angle=(slot.angle_deg + 270.0) % 360.0,
            source_id=source_id,
        ),
        LineEntity(
            kind="line",
            layer="CENTER",
            start=(cx - (half_flat + r + 2.5) * ca, cy - (half_flat + r + 2.5) * sa),
            end=(cx + (half_flat + r + 2.5) * ca, cy + (half_flat + r + 2.5) * sa),
            source_id=source_id,
        ),
    ]
    s_min_x, s_min_y, s_max_x, s_max_y = _outline_bounds(ents)
    return ents, (s_min_x, s_min_y, s_max_x, s_max_y)


def _discretize_outer_polygon(outer_ents: list[DrawingEntity]) -> list[tuple[float, float]]:
    """Convert outer profile entities into an ordered simple closed 2D polygon ring for exact containment checks."""
    if len(outer_ents) == 1 and isinstance(outer_ents[0], PolylineEntity):
        return _clean_polygon_vertices(list(outer_ents[0].vertices))

    chains: list[list[tuple[float, float]]] = []
    for ent in outer_ents:
        if ent.layer != "OUTLINE":
            continue
        if isinstance(ent, LineEntity):
            chains.append([(float(ent.start[0]), float(ent.start[1])), (float(ent.end[0]), float(ent.end[1]))])
        elif isinstance(ent, ArcEntity):
            sweep = (ent.end_angle - ent.start_angle) % 360.0
            if sweep <= 1e-6:
                sweep = 360.0
            steps = max(8, int(sweep / 5.0) + 1)
            pts_arc = [
                (
                    float(ent.center[0] + ent.radius * cos(radians(ent.start_angle + sweep * k / steps))),
                    float(ent.center[1] + ent.radius * sin(radians(ent.start_angle + sweep * k / steps))),
                )
                for k in range(steps + 1)
            ]
            chains.append(pts_arc)
        elif isinstance(ent, PolylineEntity):
            chains.append([(float(x), float(y)) for x, y in ent.vertices])

    if not chains:
        raise ValueError("outer profile contains no OUTLINE segments")
    ordered: list[tuple[float, float]] = list(chains[0])
    remaining = chains[1:]
    while remaining:
        tail = ordered[-1]
        best_i = -1
        best_rev = False
        best_dist = 1e9
        for idx_c, ch in enumerate(remaining):
            d_fwd = hypot(ch[0][0] - tail[0], ch[0][1] - tail[1])
            d_rev = hypot(ch[-1][0] - tail[0], ch[-1][1] - tail[1])
            if d_fwd < best_dist:
                best_dist, best_i, best_rev = d_fwd, idx_c, False
            if d_rev < best_dist:
                best_dist, best_i, best_rev = d_rev, idx_c, True
        chosen = remaining.pop(best_i)
        if best_rev:
            chosen = list(reversed(chosen))
        ordered.extend(chosen[1:] if best_dist <= 1e-2 else chosen)
    return _clean_polygon_vertices(ordered)


def _point_in_polygon(pt: tuple[float, float], poly: list[tuple[float, float]]) -> bool:
    """Exact ray-casting interior test for convex and concave simple polygons."""
    px, py = pt
    inside = False
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if (y1 > py) != (y2 > py):
            x_inter = x1 + (py - y1) * (x2 - x1) / (y2 - y1)
            if px < x_inter:
                inside = not inside
    return inside


def _dist_point_to_segment(pt: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
    px, py = pt
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    seg_len2 = dx * dx + dy * dy
    if seg_len2 <= 1e-12:
        return hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg_len2))
    proj_x = ax + t * dx
    proj_y = ay + t * dy
    return hypot(px - proj_x, py - proj_y)


def _min_dist_to_polygon_edges(pt: tuple[float, float], poly: list[tuple[float, float]]) -> float:
    n = len(poly)
    return min(_dist_point_to_segment(pt, poly[i], poly[(i + 1) % n]) for i in range(n))


def _assert_circle_inside_material(
    cx: float,
    cy: float,
    radius: float,
    poly: list[tuple[float, float]],
    label: str = "circle hole",
) -> None:
    if not _point_in_polygon((cx, cy), poly):
        raise ValueError(f"{label} at ({cx:g}, {cy:g}) Ø{radius * 2:g} lies outside solid plate material")
    clearance = _min_dist_to_polygon_edges((cx, cy), poly)
    if clearance <= radius + 1e-4:
        raise ValueError(
            f"{label} at ({cx:g}, {cy:g}) Ø{radius * 2:g} escapes or breaches profile boundary "
            f"(edge clearance {clearance:.3f} mm <= radius {radius:.3f} mm)"
        )


def _assert_slot_inside_material(slot: SlotCutoutFeature, poly: list[tuple[float, float]]) -> None:
    r = slot.width / 2.0
    half_flat = (slot.length - slot.width) / 2.0
    cx, cy = slot.center
    ang_rad = radians(slot.angle_deg)
    ca, sa = cos(ang_rad), sin(ang_rad)
    for frac in (-1.0, -0.5, 0.0, 0.5, 1.0):
        px = cx + frac * half_flat * ca
        py = cy + frac * half_flat * sa
        if not _point_in_polygon((px, py), poly) or _min_dist_to_polygon_edges((px, py), poly) <= r + 1e-4:
            raise ValueError(f"slot cutout at ({cx:g}, {cy:g}) ({slot.length:g}x{slot.width:g}) escapes solid plate material")


def _assert_rect_inside_material(x0: float, y0: float, x1: float, y1: float, poly: list[tuple[float, float]]) -> None:
    sample_pts: list[tuple[float, float]] = [((x0 + x1) * 0.5, (y0 + y1) * 0.5)]
    for k in range(5):
        t = k / 4.0
        sample_pts.append((x0 + (x1 - x0) * t, y0))
        sample_pts.append((x0 + (x1 - x0) * t, y1))
        sample_pts.append((x0, y0 + (y1 - y0) * t))
        sample_pts.append((x1, y0 + (y1 - y0) * t))
    for pt in sample_pts:
        if not _point_in_polygon(pt, poly) or _min_dist_to_polygon_edges(pt, poly) <= 1e-4:
            raise ValueError(f"rectangular cutout [{x0:g}..{x1:g}, {y0:g}..{y1:g}] escapes solid plate material")


# ======================================================================
# 4. Orthographic 3-View Feature Graph Builder
# ======================================================================


def build_feature_graph_geometry(
    graph: FeatureGraphSpec | dict[str, Any],
    *,
    source_id: str = "feature-graph",
) -> ParametricPartResult:
    """Compile a `FeatureGraphSpec` into verified GB/T orthographic views + dimensions."""
    spec = graph if isinstance(graph, FeatureGraphSpec) else FeatureGraphSpec.model_validate(graph)
    T = float(spec.thickness_mm)

    corner_mods = [f for f in spec.features if isinstance(f, CornerModifierFeature)]
    outer_ents, crease_xs, crease_ys = _build_outer_contour(spec.base_profile, corner_mods, source_id)
    outer_poly = _discretize_outer_polygon(outer_ents)
    min_x, min_y, max_x, max_y = _outline_bounds(outer_ents)
    W_span = round(max_x - min_x, 4)
    H_span = round(max_y - min_y, 4)

    entities: list[DrawingEntity] = []
    front_idx: list[int] = []
    top_idx: list[int] = []
    left_idx: list[int] = []

    def add_f(e: DrawingEntity) -> int:
        i = len(entities)
        entities.append(e)
        front_idx.append(i)
        return i

    def add_t(e: DrawingEntity) -> int:
        i = len(entities)
        entities.append(e)
        top_idx.append(i)
        return i

    def add_l(e: DrawingEntity) -> int:
        i = len(entities)
        entities.append(e)
        left_idx.append(i)
        return i

    first_outer_idx = -1
    for oe in outer_ents:
        idx_o = add_f(oe)
        if first_outer_idx < 0:
            first_outer_idx = idx_o

    # Add invisible/auxiliary full-span bounding anchor if outer contour was split into segments
    # so horizontal/vertical overall dimensions bind to exact full-span [min_x, max_x] & [min_y, max_y]!
    if len(outer_ents) == 1 and isinstance(outer_ents[0], PolylineEntity):
        span_anchor_idx = first_outer_idx
    else:
        span_anchor_idx = first_outer_idx

    # Track internal cutouts to project HIDDEN + CENTER lines onto top & left views
    # Each item: (x_min, x_max, x_center, y_min, y_max, y_center, eff_depth_mm, is_through)
    proj_cutouts: list[tuple[float, float, float | None, float, float, float | None, float, bool]] = []
    RepresentativeHole = tuple[int, float, str | None, str, str | None]  # (entity_idx, dia, prefix, param_key, suffix)
    rep_holes: list[RepresentativeHole] = []
    synthesized_expectations: list[dict[str, Any]] = []

    for feat in spec.features:
        if isinstance(feat, CornerModifierFeature):
            continue

        if isinstance(feat, CircleHoleFeature):
            cx, cy = feat.center
            r = feat.diameter / 2.0
            _assert_circle_inside_material(cx, cy, r, outer_poly, label="circle hole")
            if not feat.through:
                assert feat.depth_mm is not None
                if feat.depth_mm >= T - 1e-6:
                    raise ValueError(
                        f"blind hole depth ({feat.depth_mm:g} mm) must be strictly less than plate thickness ({T:g} mm)"
                    )
                eff_depth = float(feat.depth_mm)
                h_sfx: str | None = f" 深{eff_depth:g}"
            else:
                eff_depth = T
                h_sfx = None
            h_idx = add_f(CircularEntity(kind="circular", layer="OUTLINE", center=(cx, cy), radius=r, source_id=source_id))
            ext = max(r * 1.35, r + 2.0)
            add_f(LineEntity(kind="line", layer="CENTER", start=(cx - ext, cy), end=(cx + ext, cy), source_id=source_id))
            add_f(LineEntity(kind="line", layer="CENTER", start=(cx, cy - ext), end=(cx, cy + ext), source_id=source_id))
            proj_cutouts.append((cx - r, cx + r, cx, cy - r, cy + r, cy, eff_depth, feat.through))
            rep_holes.append((h_idx, feat.diameter, "⌀", "hole_diameter", h_sfx))
            synthesized_expectations.append(
                {
                    "kind": "circle_hole",
                    "center_mm": [round(cx - min_x, 4), round(cy - min_y, 4)],
                    "diameter_mm": round(feat.diameter, 4),
                    "through": bool(feat.through),
                    "depth_mm": round(eff_depth, 4),
                }
            )

        elif isinstance(feat, HoleGridFeature):
            r = feat.diameter / 2.0
            if not feat.through:
                assert feat.depth_mm is not None
                if feat.depth_mm >= T - 1e-6:
                    raise ValueError(
                        f"blind grid hole depth ({feat.depth_mm:g} mm) must be strictly less than plate thickness ({T:g} mm)"
                    )
                eff_depth = float(feat.depth_mm)
                h_sfx = f" 深{eff_depth:g}"
            else:
                eff_depth = T
                h_sfx = None
            total_holes = feat.nx * feat.ny
            first_grid_h = -1
            for ix in range(feat.nx):
                for iy in range(feat.ny):
                    hx = feat.x0 + ix * feat.pitch_x
                    hy = feat.y0 + iy * feat.pitch_y
                    _assert_circle_inside_material(hx, hy, r, outer_poly, label="grid hole")
                    hi = add_f(CircularEntity(kind="circular", layer="OUTLINE", center=(hx, hy), radius=r, source_id=source_id))
                    if first_grid_h < 0:
                        first_grid_h = hi
                    ext = max(r * 1.3, r + 1.8)
                    add_f(LineEntity(kind="line", layer="CENTER", start=(hx - ext, hy), end=(hx + ext, hy), source_id=source_id))
                    add_f(LineEntity(kind="line", layer="CENTER", start=(hx, hy - ext), end=(hx, hy + ext), source_id=source_id))
                    proj_cutouts.append((hx - r, hx + r, hx, hy - r, hy + r, hy, eff_depth, feat.through))
                    synthesized_expectations.append(
                        {
                            "kind": "circle_hole",
                            "center_mm": [round(hx - min_x, 4), round(hy - min_y, 4)],
                            "diameter_mm": round(feat.diameter, 4),
                            "through": bool(feat.through),
                            "depth_mm": round(eff_depth, 4),
                        }
                    )
            if first_grid_h >= 0:
                pref = f"{total_holes}×⌀" if total_holes > 1 else "⌀"
                rep_holes.append((first_grid_h, feat.diameter, pref, "hole_diameter", h_sfx))

        elif isinstance(feat, BoltCircleFeature):
            cx, cy = feat.center
            r_h = feat.hole_diameter / 2.0
            r_pcd = feat.pcd / 2.0
            add_f(CircularEntity(kind="circular", layer="CENTER", center=(cx, cy), radius=r_pcd, source_id=source_id))
            first_bc_h = -1
            for k in range(feat.count):
                ang = radians(feat.start_angle_deg) + 2.0 * pi * k / feat.count
                hx, hy = cx + r_pcd * cos(ang), cy + r_pcd * sin(ang)
                _assert_circle_inside_material(hx, hy, r_h, outer_poly, label="bolt-circle hole")
                hi = add_f(CircularEntity(kind="circular", layer="OUTLINE", center=(hx, hy), radius=r_h, source_id=source_id))
                if first_bc_h < 0:
                    first_bc_h = hi
                proj_cutouts.append((hx - r_h, hx + r_h, hx, hy - r_h, hy + r_h, hy, T, True))
                synthesized_expectations.append(
                    {
                        "kind": "circle_hole",
                        "center_mm": [round(hx - min_x, 4), round(hy - min_y, 4)],
                        "diameter_mm": round(feat.hole_diameter, 4),
                        "through": True,
                        "depth_mm": round(T, 4),
                    }
                )
            if first_bc_h >= 0:
                rep_holes.append((first_bc_h, feat.hole_diameter, f"{feat.count}×⌀", "hole_diameter", None))

        elif isinstance(feat, RectCutoutFeature):
            cx, cy = feat.center
            x0, y0 = cx - feat.width / 2.0, cy - feat.height / 2.0
            x1, y1 = cx + feat.width / 2.0, cy + feat.height / 2.0
            _assert_rect_inside_material(x0, y0, x1, y1, outer_poly)
            if feat.corner_radius > 0.0:
                add_f(
                    rounded_rectangle(
                        RoundedRectangleParameters(
                            width=feat.width,
                            height=feat.height,
                            radius=feat.corner_radius,
                            origin=(x0, y0),
                        ),
                        layer="OUTLINE",
                        source_id=source_id,
                    )
                )
            else:
                add_f(
                    PolylineEntity(
                        kind="polyline",
                        layer="OUTLINE",
                        vertices=[(x0, y0), (x1, y0), (x1, y1), (x0, y1)],
                        closed=True,
                        source_id=source_id,
                    )
                )
            proj_cutouts.append((x0, x1, cx, y0, y1, cy, T, True))
            synthesized_expectations.append(
                {
                    "kind": "rect_cutout",
                    "center_mm": [round(cx - min_x, 4), round(cy - min_y, 4)],
                    "width_mm": round(feat.width, 4),
                    "height_mm": round(feat.height, 4),
                }
            )

        elif isinstance(feat, SlotCutoutFeature):
            slot_ents, (sx0, sy0, sx1, sy1) = _emit_slot_entities(feat, source_id)
            _assert_slot_inside_material(feat, outer_poly)
            for se in slot_ents:
                add_f(se)
            proj_cutouts.append((sx0, sx1, feat.center[0], sy0, sy1, feat.center[1], T, True))
            synthesized_expectations.append(
                {
                    "kind": "slot_cutout",
                    "center_mm": [round(feat.center[0] - min_x, 4), round(feat.center[1] - min_y, 4)],
                    "length_mm": round(feat.length, 4),
                    "width_mm": round(feat.width, 4),
                    "angle_deg": round(feat.angle_deg, 4),
                }
            )

    views_mode = spec.views_mode
    if views_mode == "single":
        chosen_views = ["front"]
    elif views_mode == "two_view":
        chosen_views = ["front", "left"]
    else:
        chosen_views = ["front", "top", "left"]

    top_box_idx = -1
    left_box_idx = -1

    # 2. Top View (俯视图: X=[min_x, max_x] 长对正, Y=[0, T])
    if "top" in chosen_views:
        top_box_idx = add_t(
            PolylineEntity(
                kind="polyline",
                layer="OUTLINE",
                vertices=[(min_x, 0.0), (max_x, 0.0), (max_x, T), (min_x, T)],
                closed=True,
                source_id=source_id,
            )
        )
        for cx_step in crease_xs:
            add_t(LineEntity(kind="line", layer="OUTLINE", start=(cx_step, 0.0), end=(cx_step, T), source_id=source_id))
        seen_tx: set[tuple[float, float, float]] = set()
        seen_tc: set[tuple[float, float]] = set()
        for x0_c, x1_c, xc_c, _, _, _, eff_d, is_thru in proj_cutouts:
            y_floor = 0.0 if is_thru else round(T - eff_d, 4)
            for x_edge in (round(x0_c, 3), round(x1_c, 3)):
                tkey = (x_edge, y_floor, round(T, 4))
                if tkey not in seen_tx and min_x + 1e-3 < x_edge < max_x - 1e-3:
                    seen_tx.add(tkey)
                    add_t(LineEntity(kind="line", layer="HIDDEN", start=(x_edge, y_floor), end=(x_edge, T), source_id=source_id))
            if not is_thru:
                add_t(LineEntity(kind="line", layer="HIDDEN", start=(round(x0_c, 3), y_floor), end=(round(x1_c, 3), y_floor), source_id=source_id))
            if xc_c is not None:
                c_y0 = -1.8 if is_thru else max(0.0, y_floor - 1.5)
                ckey = (round(xc_c, 3), round(c_y0, 3))
                if ckey not in seen_tc:
                    seen_tc.add(ckey)
                    add_t(LineEntity(kind="line", layer="CENTER", start=(xc_c, c_y0), end=(xc_c, T + 1.8), source_id=source_id))

    # 3. Left View (左视图: X=[0, T] 宽相等, Y=[min_y, max_y] 高平齐)
    if "left" in chosen_views:
        left_box_idx = add_l(
            PolylineEntity(
                kind="polyline",
                layer="OUTLINE",
                vertices=[(0.0, min_y), (T, min_y), (T, max_y), (0.0, max_y)],
                closed=True,
                source_id=source_id,
            )
        )
        for cy_step in crease_ys:
            add_l(LineEntity(kind="line", layer="OUTLINE", start=(0.0, cy_step), end=(T, cy_step), source_id=source_id))
        seen_ly: set[tuple[float, float, float]] = set()
        seen_lc: set[tuple[float, float]] = set()
        for _, _, _, y0_c, y1_c, yc_c, eff_d, is_thru in proj_cutouts:
            x_end = T if is_thru else round(eff_d, 4)
            for y_edge in (round(y0_c, 3), round(y1_c, 3)):
                lkey = (0.0, x_end, y_edge)
                if lkey not in seen_ly and min_y + 1e-3 < y_edge < max_y - 1e-3:
                    seen_ly.add(lkey)
                    add_l(LineEntity(kind="line", layer="HIDDEN", start=(0.0, y_edge), end=(x_end, y_edge), source_id=source_id))
            if not is_thru:
                add_l(LineEntity(kind="line", layer="HIDDEN", start=(x_end, round(y0_c, 3)), end=(x_end, round(y1_c, 3)), source_id=source_id))
            if yc_c is not None:
                c_x1 = T + 1.8 if is_thru else min(T, x_end + 1.5)
                ckey = (round(yc_c, 3), round(c_x1, 3))
                if ckey not in seen_lc:
                    seen_lc.add(ckey)
                    add_l(LineEntity(kind="line", layer="CENTER", start=(-1.8, yc_c), end=(c_x1, yc_c), source_id=source_id))

    view_map: dict[str, list[int]] = {"front": front_idx}
    if "top" in chosen_views:
        view_map["top"] = top_idx
    if "left" in chosen_views:
        view_map["left"] = left_idx

    ortho_errs = verify_orthographic_consistency(entities, view_map)
    if ortho_errs:
        raise ValueError(f"feature graph orthographic projection error: {'; '.join(ortho_errs)}")

    # Synthesize clean feature-bound dimensions
    horiz_target = top_box_idx if top_box_idx >= 0 else (span_anchor_idx if len(outer_ents) == 1 else None)
    vert_target = left_box_idx if left_box_idx >= 0 else (span_anchor_idx if len(outer_ents) == 1 else None)
    dims: list[dict[str, Any]] = [
        {
            "kind": "linear",
            "value": W_span,
            "source_id": source_id,
            "owner_view": "top" if top_box_idx >= 0 else "front",
            "target_entity_index": horiz_target,
            "orientation": "horizontal",
            "param_key": "width",
        },
        {
            "kind": "linear",
            "value": H_span,
            "source_id": source_id,
            "owner_view": "left" if left_box_idx >= 0 else "front",
            "target_entity_index": vert_target,
            "orientation": "vertical",
            "param_key": "height",
        },
    ]
    if left_box_idx >= 0:
        dims.append(
            {
                "kind": "linear",
                "value": T,
                "source_id": source_id,
                "owner_view": "left",
                "target_entity_index": left_box_idx,
                "orientation": "horizontal",
                "param_key": "thickness",
            }
        )
    elif top_box_idx >= 0:
        dims.append(
            {
                "kind": "linear",
                "value": T,
                "source_id": source_id,
                "owner_view": "top",
                "target_entity_index": top_box_idx,
                "orientation": "vertical",
                "param_key": "thickness",
            }
        )

    for h_ent_idx, h_dia, h_pref, h_pkey, h_sfx in rep_holes[:2]:
        dim_entry: dict[str, Any] = {
            "kind": "diameter",
            "value": h_dia,
            "source_id": source_id,
            "owner_view": "front",
            "target_entity_index": h_ent_idx,
            "orientation": "diameter",
            "prefix": h_pref,
            "param_key": h_pkey,
        }
        if h_sfx:
            dim_entry["suffix"] = h_sfx
        dims.append(dim_entry)

    active_expectations = list(spec.intent_expectations) if spec.intent_expectations else synthesized_expectations

    return ParametricPartResult(
        views=chosen_views,
        entities=entities,
        view_entity_indices=view_map,
        dimensions=dims,
        parameters={
            "part_family": "custom-profile",
            "width_mm": W_span,
            "height_mm": H_span,
            "thickness_mm": T,
            "feature_count": len(spec.features),
            "origin_offset_mm": [round(min_x, 4), round(min_y, 4)],
            "feature_expectations": active_expectations,
        },
    )


# ======================================================================
# 5. Dual-Mode NL -> `FeatureGraphSpec` Compiler (LLM + Deterministic)
# ======================================================================

_NUMBER = r"\d+(?:\.\d+)?"
_UNIT = r"(?:毫米|厘米|公分|分米|mm|cm|dm|(?<![A-Za-z])m(?![A-Za-z])|米)"


def _to_mm(val: str | float, unit: str | None = None) -> float:
    u = (unit or "").strip().lower()
    factor = 1.0
    if u in {"cm", "厘米", "公分"}:
        factor = 10.0
    elif u in {"dm", "分米"}:
        factor = 100.0
    elif u in {"m", "米"}:
        factor = 1000.0
    return round(float(val) * factor, 6)


_POINT = rf"[（(]\s*(-?{_NUMBER})\s*({_UNIT})?\s*[,，]\s*(-?{_NUMBER})\s*({_UNIT})?\s*[）)]"
_VERTEX_PAIR_RE = re.compile(_POINT, re.IGNORECASE)
_DIAMETER_RE = re.compile(
    rf"(?:[⌀∅ØøΦφ]\s*|(?:孔径|直径)\s*[:：=为]?\s*[⌀∅ØøΦφ]?\s*)({_NUMBER})\s*({_UNIT})?",
    re.IGNORECASE,
)
_HOLE_NOUN = r"(?:通孔|盲孔|圆孔|孔)"
_HOLE_SIZE = (
    rf"(?:(?:[⌀∅ØøΦφ]\s*|(?:孔径|直径)\s*[:：=为]?\s*[⌀∅ØøΦφ]?\s*)(?P<d1>{_NUMBER})\s*(?P<u1>{_UNIT})?\s*的?"
    rf"|(?P<d2>{_NUMBER})\s*(?P<u2>{_UNIT})\s*的?"
    rf"|(?P<d3>{_NUMBER})\s*的)"
)
_PITCH_RE = re.compile(rf"(?:孔距|中心距)\s*[:：=为]?\s*({_NUMBER})\s*({_UNIT})?", re.IGNORECASE)
_DEPTH_RE = re.compile(rf"(?:孔深|深度|深)\s*[:：=为]?\s*({_NUMBER})\s*({_UNIT})?", re.IGNORECASE)
_DIRECTION_RE = re.compile(r"(?:沿\s*)?(水平|竖直|垂直)\s*(?:方向)?\s*对称")
_QUALIFIER = (
    rf"(?:(?:[⌀∅ØøΦφ]\s*|(?:孔径|直径)\s*[:：=为]?\s*[⌀∅ØøΦφ]?\s*){_NUMBER}\s*(?:{_UNIT})?"
    rf"|(?:孔距|中心距)\s*[:：=为]?\s*{_NUMBER}\s*(?:{_UNIT})?"
    rf"|(?:孔深|深度|深)\s*[:：=为]?\s*{_NUMBER}\s*(?:{_UNIT})?"
    rf"|(?:沿\s*)?(?:水平|竖直|垂直)\s*(?:方向)?\s*对称)"
)
_CENTER_ROW_RE = re.compile(
    rf"(?:中心|中间)\s*(?:开|钻|打|设|有)?\s*(?P<count>\d+|一)\s*个?\s*(?P<noun>{_HOLE_NOUN})"
    rf"(?P<details>(?:[\s,，、]*{_QUALIFIER})*)",
    re.IGNORECASE,
)


def _extract_blind_state(text_span: str, plate_thickness_mm: float) -> tuple[bool, float | None]:
    is_blind_kw = "盲孔" in text_span
    is_through_kw = "通孔" in text_span
    depths = [_to_mm(v, u) for v, u in _DEPTH_RE.findall(text_span)]
    if len(depths) > 1:
        raise ValueError("同一孔特征包含多个冲突的深度参数")
    depth_val = depths[0] if depths else None
    if is_blind_kw and is_through_kw:
        raise ValueError("同一孔特征不能同时声明为盲孔和通孔")
    if is_blind_kw:
        if depth_val is None:
            raise ValueError("盲孔需要明确指定孔深，例如：深 5 毫米")
        if depth_val >= plate_thickness_mm - 1e-6:
            raise ValueError(f"盲孔深度 ({depth_val:g} mm) 必须小于板厚 ({plate_thickness_mm:g} mm)")
        return False, depth_val
    if depth_val is not None:
        if is_through_kw and abs(depth_val - plate_thickness_mm) > 1e-4:
            raise ValueError(f"通孔深度 ({depth_val:g} mm) 与板厚 ({plate_thickness_mm:g} mm) 冲突")
        if depth_val < plate_thickness_mm - 1e-6:
            return False, depth_val
    return True, None


def _compile_center_row(
    match: re.Match[str],
    cx: float,
    cy: float,
    plate_thickness_mm: float,
) -> HoleGridFeature | CircleHoleFeature:
    full_span = match.group(0)
    details = match["details"]
    diameters = [_to_mm(v, u) for v, u in _DIAMETER_RE.findall(details)]
    directions = _DIRECTION_RE.findall(details)
    pitches = [_to_mm(v, u) for v, u in _PITCH_RE.findall(details)]
    through, depth_mm = _extract_blind_state(full_span, plate_thickness_mm)
    count = 1 if match["count"] == "一" else int(match["count"])
    if count == 1 and len(diameters) == 1 and not pitches:
        return CircleHoleFeature(center=(cx, cy), diameter=diameters[0], through=through, depth_mm=depth_mm)
    if len(diameters) != 1 or len(directions) != 1 or len(pitches) != 1:
        raise ValueError("中心对称孔组需要指定孔径、水平或竖直对称方向及孔中心距")
    pitch = pitches[0]
    diameter = diameters[0]
    if count < 2 or pitch <= diameter:
        raise ValueError("对称孔组至少需要两个孔，且孔距应大于孔径")
    horizontal = directions[0] == "水平"
    nx, ny = (count, 1) if horizontal else (1, count)
    return HoleGridFeature(
        nx=nx,
        ny=ny,
        diameter=diameter,
        x0=cx - (nx - 1) * pitch / 2,
        y0=cy - (ny - 1) * pitch / 2,
        pitch_x=pitch if horizontal else 0,
        pitch_y=0 if horizontal else pitch,
        through=through,
        depth_mm=depth_mm,
    )


def compile_nl_to_feature_graph(
    text: str,
    *,
    llm_callable: Callable[[str, dict[str, Any]], dict[str, Any] | str] | None = None,
    allow_general_plate: bool = False,
) -> FeatureGraphSpec | None:
    """Compile non-standard multi-feature plate/profile descriptions into `FeatureGraphSpec`."""
    clean = (text or "").strip()
    if not clean:
        return None

    if llm_callable is not None:
        raw = llm_callable(clean, {"schema": FeatureGraphSpec.model_json_schema()})
        data = json.loads(raw) if isinstance(raw, str) else raw
        return FeatureGraphSpec.model_validate(data)

    api_key = os.environ.get("CAD_SKILL_LLM_API_KEY", "").strip()
    base_url = os.environ.get("CAD_SKILL_LLM_BASE_URL", "").strip()
    model_name = os.environ.get("CAD_SKILL_LLM_MODEL", "gpt-4o-mini").strip()
    if api_key and base_url.startswith("https://"):
        try:
            sys_msg = (
                "Output ONLY valid JSON matching schema_version='cad-feature-graph/v1' (FeatureGraphSpec) "
                "for non-standard 2D plate/bracket geometry, or {{\"skip\": true}} if it is a standard flange/gear/shaft."
            )
            req_body = json.dumps(
                {
                    "model": model_name,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": sys_msg},
                        {"role": "user", "content": clean},
                    ],
                    "temperature": 0.0,
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                f"{base_url.rstrip('/')}/chat/completions",
                data=req_body,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            parsed = json.loads(body["choices"][0]["message"]["content"])
            if not parsed.get("skip") and "base_profile" in parsed:
                return FeatureGraphSpec.model_validate(parsed)
        except Exception:
            pass

    # Deterministic offline recognition of non-standard custom profiles:
    # Triggers when user specifies >=3 polygon vertices, custom plate keywords, coordinate holes/slots, blind holes, or explicit custom-profile mode
    has_custom_kw = bool(
        re.search(
            r"多边形|顶点|异形|连接板|多孔.*(?:底板|安装板)|[TL][型形][^\n，。]{0,8}?(?:板|滑块|垫块|块|座)|凹形板|方槽|矩形槽|阵列.*孔|盲孔"
            rf"|(?:在\s*)?{_POINT}[^。\n]{{0,32}}(?:孔|槽)",
            clean,
            re.IGNORECASE,
        )
    )
    if not allow_general_plate and not has_custom_kw:
        return None

    # 1. Determine base profile
    base: BaseProfileSpec | None = None
    m_poly_line = re.search(rf"(?:轮廓顶点|顶点|多边形)[^（(\n。；]*{_POINT}(?:[\s、,，]*{_POINT})+", clean)
    if m_poly_line:
        v_pairs = [(_to_mm(x, ux), _to_mm(y, uy)) for x, ux, y, uy in _VERTEX_PAIR_RE.findall(m_poly_line.group(0))]
        if len(v_pairs) >= 3:
            base = PolygonProfile(vertices=v_pairs)

    if base is None and re.search(r"L[型形][^\n，。]{0,8}?板|凹形板", clean, re.IGNORECASE):
        m_lw = re.search(rf"(?:总长|板长|总宽|长)\s*[:：=]?\s*({_NUMBER})\s*({_UNIT})?", clean)
        m_lh = re.search(rf"(?:总高|板宽|高度|高)\s*[:：=]?\s*({_NUMBER})\s*({_UNIT})?", clean)
        m_notch = re.search(rf"(?:缺口|切角|右上缺口)\s*[:：=]?\s*({_NUMBER})\s*({_UNIT})?\s*[×xX*]\s*({_NUMBER})\s*({_UNIT})?", clean)
        if m_lw and m_lh:
            tot_w = _to_mm(m_lw.group(1), m_lw.group(2))
            tot_h = _to_mm(m_lh.group(1), m_lh.group(2))
            if m_notch:
                nw = _to_mm(m_notch.group(1), m_notch.group(2) or m_notch.group(4))
                nh = _to_mm(m_notch.group(3), m_notch.group(4) or m_notch.group(2))
            else:
                nw, nh = round(tot_w * 0.5, 2), round(tot_h * 0.5, 2)
            if 0.0 < nw < tot_w and 0.0 < nh < tot_h:
                base = PolygonProfile(
                    vertices=[
                        (0.0, 0.0),
                        (tot_w, 0.0),
                        (tot_w, tot_h - nh),
                        (tot_w - nw, tot_h - nh),
                        (tot_w - nw, tot_h),
                        (0.0, tot_h),
                    ]
                )

    if base is None and re.search(r"T[型形][^\n，。]{0,8}?(?:板|滑块|垫块|块|座)", clean, re.IGNORECASE):
        m_tw = re.search(rf"(?:顶宽|头部宽|总宽|上宽)\s*[:：=]?\s*({_NUMBER})\s*({_UNIT})?", clean)
        m_th = re.search(rf"(?:总高|高度|高)\s*[:：=]?\s*({_NUMBER})\s*({_UNIT})?", clean)
        m_sw = re.search(rf"(?:腹板宽|立柱宽|下宽|柄宽)\s*[:：=]?\s*({_NUMBER})\s*({_UNIT})?", clean)
        m_fh = re.search(rf"(?:翼缘高|头部高|上高|横梁高)\s*[:：=]?\s*({_NUMBER})\s*({_UNIT})?", clean)
        if m_tw and m_th:
            top_w = _to_mm(m_tw.group(1), m_tw.group(2))
            tot_h = _to_mm(m_th.group(1), m_th.group(2))
            stem_w = _to_mm(m_sw.group(1), m_sw.group(2)) if m_sw else round(top_w * 0.4, 1)
            flange_h = _to_mm(m_fh.group(1), m_fh.group(2)) if m_fh else round(tot_h * 0.35, 1)
            x_in = (top_w - stem_w) / 2.0
            y_step = tot_h - flange_h
            base = PolygonProfile(
                vertices=[
                    (x_in, 0.0),
                    (x_in + stem_w, 0.0),
                    (x_in + stem_w, y_step),
                    (top_w, y_step),
                    (top_w, tot_h),
                    (0.0, tot_h),
                    (0.0, y_step),
                    (x_in, y_step),
                ]
            )

    if base is None:
        m_w = re.search(rf"(?:总长|板长|底板长|总宽|(?<!槽)(?<!腹板)(?<!立柱)长|(?<!槽)(?<!腹板)宽度)\s*[:：=]?\s*({_NUMBER})\s*({_UNIT})?", clean)
        m_h = re.search(rf"(?:板宽|总高|高度|(?<!翼缘)(?<!头部)高)\s*[:：=]?\s*({_NUMBER})\s*({_UNIT})?", clean)
        m_len_only = re.search(rf"(?:总长|板长|底板长|(?<!槽)(?<!腹板)(?<!立柱)长(?:度)?)\s*[:：=]?\s*({_NUMBER})\s*({_UNIT})?", clean)
        m_wid_only = re.search(
            rf"(?:总宽|板宽|(?<!底板)(?<!齿轮)(?<!槽)(?<!顶)(?<!腹板)(?<!立柱)(?<!柄)宽(?:度)?)\s*[:：=]?\s*({_NUMBER})\s*({_UNIT})?",
            clean,
        )
        m_3dim = re.search(
            rf"(?P<w>{_NUMBER})\s*(?P<uw>{_UNIT})?\s*[×xX*]\s*(?P<h>{_NUMBER})\s*(?P<uh>{_UNIT})?\s*[×xX*]\s*(?P<t>{_NUMBER})\s*(?P<ut>{_UNIT})?",
            clean,
        )
        if m_w and m_h:
            base = RectProfile(width=_to_mm(m_w.group(1), m_w.group(2)), height=_to_mm(m_h.group(1), m_h.group(2)), origin=(0.0, 0.0))
        elif m_len_only and m_wid_only:
            base = RectProfile(width=_to_mm(m_len_only.group(1), m_len_only.group(2)), height=_to_mm(m_wid_only.group(1), m_wid_only.group(2)), origin=(0.0, 0.0))
        elif m_wid_only and m_h:
            base = RectProfile(width=_to_mm(m_wid_only.group(1), m_wid_only.group(2)), height=_to_mm(m_h.group(1), m_h.group(2)), origin=(0.0, 0.0))
        elif m_3dim:
            u_shared = m_3dim.group("ut")
            w_v = _to_mm(m_3dim.group("w"), m_3dim.group("uw") or u_shared)
            h_v = _to_mm(m_3dim.group("h"), m_3dim.group("uh") or u_shared)
            base = RectProfile(width=w_v, height=h_v, origin=(0.0, 0.0))

    if base is None:
        return None

    # Thickness
    m_thick = re.search(rf"(?:板厚|厚度|厚)\s*[:：=]?\s*({_NUMBER})\s*({_UNIT})?", clean)
    if m_thick:
        thick_v = _to_mm(m_thick.group(1), m_thick.group(2))
    else:
        m_3t = re.search(rf"{_NUMBER}\s*(?:{_UNIT})?\s*[×xX*]\s*{_NUMBER}\s*(?:{_UNIT})?\s*[×xX*]\s*(?P<t>{_NUMBER})\s*(?P<ut>{_UNIT})?", clean)
        thick_v = _to_mm(m_3t.group("t"), m_3t.group("ut")) if m_3t else 12.0

    # Compute base bounds so relative features ("中心", "四角距边") know exact [bx0, by0, bx1, by1]
    preview_outer, _, _ = _build_outer_contour(base, [], "probe")
    bx0, by0, bx1, by1 = _outline_bounds(preview_outer)
    bw, bh = bx1 - bx0, by1 - by0
    bcx, bcy = 0.5 * (bx0 + bx1), 0.5 * (by0 + by1)

    feats: list[FeatureNode] = []
    expectations: list[dict[str, Any]] = []

    def _rec_hole_exp(cx_v: float, cy_v: float, dia_v: float, thru_v: bool, dep_v: float | None) -> None:
        expectations.append(
            {
                "kind": "circle_hole",
                "center_mm": [round(cx_v - bx0, 4), round(cy_v - by0, 4)],
                "diameter_mm": round(dia_v, 4),
                "through": bool(thru_v),
                "depth_mm": round(thick_v if thru_v else float(dep_v or thick_v), 4),
            }
        )

    # Corner fillet / chamfer
    m_fil = re.search(rf"(?:四角|倒圆角|圆角)\s*[:：=]?\s*[Rr]?\s*({_NUMBER})\s*({_UNIT})?", clean)
    m_cham = re.search(rf"(?:四角)?(?:倒角|斜角)\s*[:：=]?\s*[Cc]?\s*({_NUMBER})\s*({_UNIT})?", clean)
    if m_fil:
        feats.append(CornerModifierFeature(mode="fillet", size=_to_mm(m_fil.group(1), m_fil.group(2))))
    elif m_cham and not m_fil:
        feats.append(CornerModifierFeature(mode="chamfer", size=_to_mm(m_cham.group(1), m_cham.group(2))))

    # Hole grid ("距边 20 布置 2×2 阵列 Ø10" or "四角距边 18 钻 4×Φ10")
    m_grid = re.search(
        rf"距边\s*(?P<ins>{_NUMBER})\s*(?P<ui>{_UNIT})?[^。；\n]{{0,24}}?(?:(?P<nx>\d+)\s*[×xX*]\s*(?P<ny>\d+)\s*阵列[^0-9]*(?P<gd>{_NUMBER})\s*(?P<ug>{_UNIT})?|4\s*[×xX*]\s*[⌀∅ØøΦφ]?\s*(?P<d4>{_NUMBER})\s*(?P<u4>{_UNIT})?)",
        clean,
    )
    if m_grid:
        inset = _to_mm(m_grid.group("ins"), m_grid.group("ui"))
        nx = int(m_grid.group("nx") or 2)
        ny = int(m_grid.group("ny") or 2)
        gdia = _to_mm(m_grid.group("gd"), m_grid.group("ug")) if m_grid.group("gd") else _to_mm(m_grid.group("d4"), m_grid.group("u4"))
        px = (bw - 2.0 * inset) / max(1, nx - 1) if nx > 1 else 0.0
        py = (bh - 2.0 * inset) / max(1, ny - 1) if ny > 1 else 0.0
        hg_feat = HoleGridFeature(nx=nx, ny=ny, diameter=gdia, x0=bx0 + inset, y0=by0 + inset, pitch_x=px, pitch_y=py)
        feats.append(hg_feat)
        for ix in range(nx):
            for iy in range(ny):
                _rec_hole_exp(bx0 + inset + ix * px, by0 + inset + iy * py, gdia, True, None)

    # Process remaining feature directives without splitting a coordinate pair at its comma.
    body_text = clean
    if m_poly_line:
        body_text = body_text.replace(m_poly_line.group(), "", 1)
    if m_grid:
        body_text = body_text.replace(m_grid.group(), "", 1)
    for match in _CENTER_ROW_RE.finditer(body_text):
        crow = _compile_center_row(match, bcx, bcy, thick_v)
        feats.append(crow)
        if isinstance(crow, CircleHoleFeature):
            _rec_hole_exp(crow.center[0], crow.center[1], crow.diameter, crow.through, crow.depth_mm)
        else:
            for ix in range(crow.nx):
                for iy in range(crow.ny):
                    _rec_hole_exp(crow.x0 + ix * crow.pitch_x, crow.y0 + iy * crow.pitch_y, crow.diameter, crow.through, crow.depth_mm)
    body_text = _CENTER_ROW_RE.sub("", body_text)

    # Centered rectangular cutout ("中心开 40×24 矩形方槽/方孔")
    m_rcut = re.search(
        rf"(?:中心|中间)[^0-9，。；]{{0,10}}(?P<rw>{_NUMBER})\s*(?P<urw>{_UNIT})?\s*[×xX*]\s*(?P<rh>{_NUMBER})\s*(?P<urh>{_UNIT})?\s*的?\s*(?:矩形槽|方槽|方孔|窗口)",
        body_text,
    )
    if m_rcut:
        u_rc = m_rcut.group("urh") or m_rcut.group("urw")
        rw_mm = _to_mm(m_rcut.group("rw"), m_rcut.group("urw") or u_rc)
        rh_mm = _to_mm(m_rcut.group("rh"), m_rcut.group("urh") or u_rc)
        feats.append(RectCutoutFeature(center=(bcx, bcy), width=rw_mm, height=rh_mm))
        expectations.append(
            {
                "kind": "rect_cutout",
                "center_mm": [round(bcx - bx0, 4), round(bcy - by0, 4)],
                "width_mm": round(rw_mm, 4),
                "height_mm": round(rh_mm, 4),
            }
        )
        body_text = body_text.replace(m_rcut.group(), "", 1)

    # Single center hole (through or blind, with mm/cm units)
    center_hole_re = re.compile(
        rf"(?:中心|中间)\s*(?:开|钻|打|设|有)?\s*"
        rf"(?:(?:一|1)\s*个\s*(?P<dbare>{_NUMBER})|(?:(?:一|1)\s*个\s*)?{_HOLE_SIZE})\s*(?P<cnoun>{_HOLE_NOUN})"
        rf"(?P<ctrail>(?:[\s,，、]*(?:孔深|深度|深)\s*[:：=为]?\s*{_NUMBER}\s*(?:{_UNIT})?)*)",
        re.IGNORECASE,
    )
    for hole in center_hole_re.finditer(body_text):
        if hole.group("dbare") is not None:
            dia_mm = float(hole.group("dbare"))
        elif hole.group("d1") is not None:
            dia_mm = _to_mm(hole.group("d1"), hole.group("u1"))
        elif hole.group("d2") is not None:
            dia_mm = _to_mm(hole.group("d2"), hole.group("u2"))
        else:
            dia_mm = float(hole.group("d3"))
        thru_c, dep_c = _extract_blind_state(hole.group(0), thick_v)
        feats.append(CircleHoleFeature(center=(bcx, bcy), diameter=dia_mm, through=thru_c, depth_mm=dep_c))
        _rec_hole_exp(bcx, bcy, dia_mm, thru_c, dep_c)
    body_text = center_hole_re.sub("", body_text)

    centered_origin = bool(re.search(r"(?:以)?(?:板)?中心\s*为(?:坐标)?原点", clean))
    # A comma between consecutive tuples separates coordinates sharing a diameter.
    body_text = re.sub(r"(?<=[）)])\s*[,，]\s*(?=[（(])", "、", body_text)
    # Split compound conjunctions between distinct feature directives (e.g. "在(30,40)钻Ø10通孔并在(90,40)开20×8长槽")
    body_text = re.sub(
        r"(?<=[孔槽口窗米mM称\d])\s*(?:并且|同时|以及|另外|再|并|且|和|与)\s*(?=(?:在|于|中心|中间|距边|四角|开|钻|打|设|铣|[（(]))",
        "；",
        body_text,
    )
    # Do not split on commas inside coordinate pairs or commas introducing trailing attribute qualifiers (深/孔径/孔距/对称)
    clause_split_re = re.compile(
        rf"[；;。\n]|[,，](?!\s*(?:-?{_NUMBER}\s*(?:{_UNIT})?\s*[）)]|(?:孔深|深度|深|孔径|直径|孔距|中心距|沿\s*(?:水平|竖直|垂直)|对称)))"
    )
    for clause in clause_split_re.split(body_text):
        points = _VERTEX_PAIR_RE.findall(clause)
        centers = [
            (_to_mm(x, ux) + bcx, _to_mm(y, uy) + bcy) if centered_origin else (_to_mm(x, ux), _to_mm(y, uy))
            for x, ux, y, uy in points
        ]
        detail = _VERTEX_PAIR_RE.sub("", clause)
        has_slot_kw = bool(re.search(r"腰形槽|长圆槽|长槽", detail))
        has_hole_kw = bool(re.search(r"(?<!方)孔", detail))
        if points and has_slot_kw and has_hole_kw:
            raise ValueError(f"同一坐标子句同时包含圆孔与长槽，请分别明确各自坐标：{clause.strip()}")
        if points and has_slot_kw:
            size = re.search(rf"({_NUMBER})\s*({_UNIT})?\s*[×xX*]\s*({_NUMBER})\s*({_UNIT})?", detail)
            if not size:
                raise ValueError("坐标长槽需要指定长度与宽度")
            u_slot = size.group(4) or size.group(2)
            slen_mm = _to_mm(size.group(1), size.group(2) or u_slot)
            swid_mm = _to_mm(size.group(3), size.group(4) or u_slot)
            for center in centers:
                feats.append(SlotCutoutFeature(center=center, length=slen_mm, width=swid_mm))
                expectations.append(
                    {
                        "kind": "slot_cutout",
                        "center_mm": [round(center[0] - bx0, 4), round(center[1] - by0, 4)],
                        "length_mm": round(slen_mm, 4),
                        "width_mm": round(swid_mm, 4),
                        "angle_deg": 0.0,
                    }
                )
        elif points and has_hole_kw:
            diameters = [_to_mm(v, u) for v, u in _DIAMETER_RE.findall(detail)]
            if not diameters:
                diameters = [
                    _to_mm(v, u)
                    for v, u in re.findall(rf"({_NUMBER})\s*({_UNIT})\s*的?\s*{_HOLE_NOUN}", detail, re.IGNORECASE)
                ]
            if len(diameters) != 1:
                raise ValueError("坐标孔需要明确指定孔径，例如在 (30,40) 钻 Ø10 通孔")
            requested_count = re.search(r"(?:钻|开|打)\s*(\d+)\s*(?:个|处)", detail)
            if requested_count and int(requested_count[1]) != len(centers):
                raise ValueError("请求的孔数与坐标数不一致")
            thru_h, dep_h = _extract_blind_state(detail, thick_v)
            for center in centers:
                feats.append(CircleHoleFeature(center=center, diameter=diameters[0], through=thru_h, depth_mm=dep_h))
                _rec_hole_exp(center[0], center[1], diameters[0], thru_h, dep_h)
        elif re.search(r"(?:钻|开|打|设|布置)[^。；;\n]{0,24}孔|[⌀∅ØøΦφ]\s*\d+[.\d]*\s*(?:通孔|盲孔|圆孔|孔)|(?:孔径|直径)\s*[:：=为]?\s*\d", clause):
            raise ValueError(f"请明确孔的数量、位置和孔径：{clause.strip()}")

    return FeatureGraphSpec(
        base_profile=base,
        thickness_mm=thick_v,
        features=feats,
        intent_expectations=expectations,
    )
