"""Constraint-based deterministic placement for GB/T mechanical sheets."""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal, InvalidOperation
from math import atan, atan2, ceil, cos, degrees, hypot, isfinite, radians, sin
from sys import float_info

from cad_skill_core.fonts.metrics import measure_text_width_mm
from cad_skill_core.geometry.contours import compile_contour
from cad_skill_core.geometry.entities import (
    ArcEntity, CircleEntity, CircularEntity, ContourEntity, DimensionEntity, HatchEntity, LeaderEntity,
    LineEntity, MTextEntity, PolylineEntity, SplineEntity, TextEntity, to_circular,
)
from cad_skill_core.geometry.shaft_binding import SHAFT_KEY, validate_shaft_binding
from cad_skill_core.schema.models import Dimension, DrawingSpec
from cad_skill_core.standards.profile import DrawingStandard, ProtectedZone

from .models import AnnotationLayout, Bounds, GeometryBounds, LayoutOverflowError, LayoutPlan, PartsListLayout, PartListRow, ViewLayout


_VIEW_PRIORITY = ("front", "top", "bottom", "right", "left")
_PRINT_MARGIN_MM = 10.0
_FRAME_CONTENT_CLEARANCE_MM = 2.0
_TABLE_ROW_HEIGHT_MM = 8.0
_TEXT_LINE_HEIGHT_MM = 8.0


class _ScaleRepresentationError(ValueError):
    pass


def plan_layout(spec: DrawingSpec, standard: DrawingStandard) -> LayoutPlan:
    """Return a deterministic geometry-aware sheet plan.

    ``Geometry.view_entity_indices`` explicitly assigns entities to views.
    Legacy specifications assign all entities to ``front`` (or the first view).
    Each view retains the uniform scale and translation used to transform its
    associated source DXF entities during annotation application.
    """
    validate_shaft_binding(spec)
    requested_scale = spec.sheet.scale
    try:
        requested = _parse_scale(requested_scale)
        plan = _plan_at_scale(spec, standard, requested)
    except _ScaleRepresentationError as error:
        raise _unrepresentable_scale(requested_scale) from error
    if plan is not None:
        return plan
    fixed_constraint_issue = _fixed_constraint_issue(spec, standard)
    if fixed_constraint_issue == "larger-sheet-required":
        raise LayoutOverflowError(requested_scale, "larger-sheet-required")
    if fixed_constraint_issue == "fixed-content-overflow":
        raise LayoutOverflowError(
            requested_scale,
            "wrap-content-or-larger-sheet",
            reason="fixed-content-overflow",
        )
    for candidate, label in _fitting_scale_candidates(requested):
        try:
            if _plan_at_scale(spec, standard, candidate) is not None:
                raise LayoutOverflowError(requested_scale, label)
        except _ScaleRepresentationError as error:
            raise _unrepresentable_scale(requested_scale) from error
    raise AssertionError("unreachable engineering scale search")


def _fixed_constraint_issue(
    spec: DrawingSpec,
    standard: DrawingStandard,
) -> str | None:
    sheet = standard.sheets[spec.sheet.size]
    width, height = (sheet.height_mm, sheet.width_mm) if spec.sheet.orientation == "portrait" else (sheet.width_mm, sheet.height_mm)
    printable = Bounds(_PRINT_MARGIN_MM, _PRINT_MARGIN_MM, width - _PRINT_MARGIN_MM, height - _PRINT_MARGIN_MM)
    title = _protected_bounds(printable, standard.protected_zones["title_block"])
    rows = _parts_rows(spec)
    zones = _side_zones(
        printable,
        title,
        len(rows),
        len(spec.requirements.technical_notes) + len(spec.annotations),
    )
    if zones is None:
        return "larger-sheet-required"
    parts_bounds, notes_bounds = zones
    del parts_bounds
    text_height = standard.text_styles["normal"].height_mm
    width_factor = standard.text_styles["normal"].width_factor
    has_mat_cell = _use_part_material_cell(spec, title, text_height, width_factor)
    title_avail = (title.width - 22.0 - 48.0 - 8.0) if has_mat_cell else (title.width - 22.0 - 8.0)
    is_zh = spec.sheet.title_block_language == "zh"
    dwg_text = (
        f"图号  {spec.project.drawing_number or '—'}"
        if is_zh
        else f"DWG NO.  {spec.project.drawing_number or '-'}"
    )
    scale_text = (
        f"比例 {spec.sheet.scale}   {spec.sheet.size}   毫米"
        if is_zh
        else f"SCALE {spec.sheet.scale}   {spec.sheet.size}   MM"
    )
    fixed_widths = [
        (spec.project.name, title_avail),
        (dwg_text, 78.0),
        (scale_text, 90.0),
        *((note.text, notes_bounds.width - 5.0) for note in spec.requirements.technical_notes),
        *((annotation.text, notes_bounds.width - 5.0) for annotation in spec.annotations),
        *((row.item, 78.0) for row in rows),
        *((str(row.quantity), 20.0) for row in rows),
        *((row.material, 44.0) for row in rows if row.material),
    ]
    if any(
        max(text_height, measure_text_width_mm(value, text_height, width_factor=width_factor)) > available
        for value, available in fixed_widths
    ):
        return "fixed-content-overflow"
    return None


def _extract_linear_dimension_decimals(spec: DrawingSpec | None) -> int | None:
    if spec is None:
        return None
    raw = spec.geometry.parameters.get("linear_dimension_decimals")
    if isinstance(raw, int) and not isinstance(raw, bool) and 0 <= raw <= 6:
        return int(raw)
    return None


def _plan_at_scale(spec: DrawingSpec, standard: DrawingStandard, scale: Decimal) -> LayoutPlan | None:
    _representable_scale(scale)
    sheet = standard.sheets[spec.sheet.size]
    width, height = (sheet.height_mm, sheet.width_mm) if spec.sheet.orientation == "portrait" else (sheet.width_mm, sheet.height_mm)
    printable = Bounds(_PRINT_MARGIN_MM, _PRINT_MARGIN_MM, width - _PRINT_MARGIN_MM, height - _PRINT_MARGIN_MM)
    title = _protected_bounds(printable, standard.protected_zones["title_block"])
    rows = _parts_rows(spec)
    zones = _side_zones(printable, title, len(rows), len(spec.requirements.technical_notes) + len(spec.annotations))
    if zones is None:
        return None
    parts_bounds, notes_bounds = zones
    view_region = Bounds(
        printable.min_x + _FRAME_CONTENT_CLEARANCE_MM,
        printable.min_y + _FRAME_CONTENT_CLEARANCE_MM,
        printable.max_x - _FRAME_CONTENT_CLEARANCE_MM,
        printable.max_y - _FRAME_CONTENT_CLEARANCE_MM,
    )
    views = _place_views(
        spec,
        scale,
        standard.spacing.view_gap_mm,
        view_region,
        (title, parts_bounds, notes_bounds),
    )
    if views is None:
        return None
    parts = PartsListLayout(parts_bounds, rows)
    annotations = _annotation_layouts(spec, views, printable, title, notes_bounds, parts, standard)
    if not all(printable.contains(annotation.bounds) for annotation in annotations):
        return None
    return LayoutPlan(
        Bounds(0.0, 0.0, width, height), printable, title, notes_bounds, parts, views, annotations,
        standard.text_styles["normal"].height_mm, standard.dimension.gap_mm,
        standard.dimension.text_height_mm, standard.dimension.arrow_size_mm,
        tuple((name, style.linetype, style.lineweight_mm, style.color) for name, style in sorted(standard.layers.items())),
        tuple((name, style.font, style.height_mm, style.width_factor) for name, style in sorted(standard.text_styles.items())),
        linear_dimension_decimals=_extract_linear_dimension_decimals(spec),
    )


def _protected_bounds(printable: Bounds, zone: ProtectedZone) -> Bounds:
    margin = zone.margin_mm
    if zone.anchor == "bottom-right":
        return Bounds(printable.max_x - margin - zone.width_mm, printable.min_y + margin, printable.max_x - margin, printable.min_y + margin + zone.height_mm)
    if zone.anchor == "bottom-left":
        return Bounds(printable.min_x + margin, printable.min_y + margin, printable.min_x + margin + zone.width_mm, printable.min_y + margin + zone.height_mm)
    if zone.anchor == "top-right":
        return Bounds(printable.max_x - margin - zone.width_mm, printable.max_y - margin - zone.height_mm, printable.max_x - margin, printable.max_y - margin)
    return Bounds(printable.min_x + margin, printable.max_y - margin - zone.height_mm, printable.min_x + margin + zone.width_mm, printable.max_y - margin)


def _side_zones(printable: Bounds, title: Bounds, row_count: int, note_count: int) -> tuple[Bounds, Bounds] | None:
    if row_count > 0:
        parts_height = (row_count + 1) * _TABLE_ROW_HEIGHT_MM
        parts_bounds = Bounds(title.min_x, title.max_y, printable.max_x, title.max_y + parts_height)
        stack_top = parts_bounds.max_y
    else:
        parts_bounds = Bounds(title.min_x, title.max_y - 0.1, printable.max_x, title.max_y)
        stack_top = title.max_y

    if note_count > 0:
        notes_min_y = stack_top + 6.0
        notes_height = 8.0 + (note_count + 1) * _TEXT_LINE_HEIGHT_MM
        if notes_min_y + notes_height > printable.max_y:
            return None
        notes_bounds = Bounds(title.min_x, notes_min_y, printable.max_x, notes_min_y + notes_height)
    else:
        if stack_top > printable.max_y:
            return None
        notes_bounds = Bounds(title.min_x, stack_top - 0.1, printable.max_x, stack_top)
    return parts_bounds, notes_bounds


def is_external_assembly_bom(spec: DrawingSpec) -> bool:
    """Only HLR projections without per-part geometry bindings use table-only item numbers."""
    params = spec.geometry.parameters
    filename = params.get("projected_from_3d_file")
    return (
        spec.project.drawing_type == "assembly"
        and params.get("external_assembly_bom") is True
        and isinstance(filename, str) and bool(filename.strip())
        and any(p.id == "hlr-3d-src" and p.file == filename and p.locator == "3D-BRep/Mesh" for p in spec.provenance)
        and bool(spec.geometry.view_entity_indices)
        and bool(spec.geometry.entities)
        and all(item.source_id == "hlr-3d-src" for item in spec.parts_list)
        and all(entity.source_id == "hlr-3d-src" for entity in spec.geometry.entities)
    )


def _parts_rows(spec: DrawingSpec) -> tuple[PartListRow, ...]:
    if spec.project.drawing_type != "assembly":
        return ()
    seen: set[str] = set()
    rows: list[PartListRow] = []
    for item_no, item in enumerate(spec.parts_list, start=1):
        if item.item.casefold() in seen:
            raise ValueError(f"assembly parts list item is not unique: {item.item}")
        seen.add(item.item.casefold())
        rows.append(PartListRow(item_no, item.item, item.quantity, item.material))
    return tuple(rows)


def _place_views(spec: DrawingSpec, scale: Decimal, gap: float, printable: Bounds, protected: tuple[Bounds, ...]) -> tuple[ViewLayout, ...] | None:
    names = _ordered_view_names(spec.requirements.views)
    groups = _entity_groups(spec, names)
    exact_sources = {name: _exact_group_bounds([spec.geometry.entities[index] for index in group]) if group else None for name, group in groups.items()}
    sources = {name: _group_bounds(spec, group) for name, group in groups.items()}
    front_source, top_source = sources.get("front"), sources.get("top")
    external = bool(spec.geometry.parameters.get("projected_from_3d_file"))
    if (external or spec.geometry.parameters.get("part_family") == "flange") and front_source and top_source:
        # Reserve one X range before scaling. A flange centerline or a
        # zero-width edge's envelope can extend beyond the other view.
        xmin = min(front_source[0], top_source[0])
        xmax = max(front_source[2], top_source[2])
        sources["front"] = (xmin, front_source[1], xmax, front_source[3])
        sources["top"] = (xmin, top_source[1], xmax, top_source[3])
    if external and sources.get("front") and sources.get("left"):
        # HLR uses the same model Z datum in the front and side views.
        front_source, side_source = sources["front"], sources["left"]
        ymin = min(front_source[1], side_source[1])
        ymax = max(front_source[3], side_source[3])
        sources["front"] = (front_source[0], ymin, front_source[2], ymax)
        sources["left"] = (side_source[0], ymin, side_source[2], ymax)
    sizes = {name: _view_size(spec, name, sources[name], scale) for name in names}
    # Reserve the maximum leading overhang in each projection direction.
    # Collision checks still include all geometry, including CENTER and HIDDEN.
    padding = {name: [0.0, 0.0] for name in names}
    if "front" in names:
        for axis, family in enumerate((("front", "top", "bottom"), ("front", "left", "right"))):
            offsets = {}
            for name in family:
                source = sources.get(name)
                if source is None:
                    continue
                outlines = [spec.geometry.entities[i] for i in groups[name]
                            if spec.geometry.entities[i].layer == "OUTLINE"]
                if outlines:
                    box = _exact_group_bounds(outlines)
                    offsets[name] = ((box.min_x, box.min_y)[axis] - source[axis]) * float(scale)
            if "front" in offsets:
                leading = max(offsets.values())
                for name, value in offsets.items():
                    padding[name][axis] = leading - value
    for name, (dx, dy) in padding.items():
        width, height = sizes[name]
        sizes[name] = width + dx, height + dy
    placed: dict[str, Bounds] = {}
    front_right_pad = 14.0 * sum(
        1 for d in spec.dimensions if (d.owner_view in {None, "front"}) and d.orientation == "vertical"
    )
    if "front" in sizes:
        right_width = sizes.get("right", (0.0, 0.0))[0]
        right_left_pad = 10.0 if ("right" in sizes and any(d.owner_view == "right" for d in spec.dimensions)) else 0.0
        top_height = sizes.get("top", (0.0, 0.0))[1]
        needs_balloons = spec.project.drawing_type == "assembly" and spec.parts_list and not is_external_assembly_bom(spec)
        balloon_margin = 8.0 * len(spec.parts_list) + 12.0 if needs_balloons and "right" not in sizes else (12.0 if any(d.orientation == "aligned" for d in spec.dimensions) else 0.0)
        front_horiz_dims = sum(
            1
            for d in spec.dimensions
            if (d.owner_view in {None, "front"}) and d.orientation in {None, "horizontal"}
        )
        top_horiz_dims = sum(
            1
            for d in spec.dimensions
            if d.owner_view == "top" and d.orientation in {None, "horizontal"}
        )
        top_y_base = printable.min_y + 12.0 * top_horiz_dims
        front_y_base = (
            (top_y_base + top_height + gap + 12.0 * front_horiz_dims)
            if "top" in sizes
            else (printable.min_y + 12.0 * max(front_horiz_dims, len(spec.dimensions) if not any(d.owner_view for d in spec.dimensions) else 0))
        )
        front = _bounds(
            printable.min_x + (right_left_pad + right_width + gap if "right" in sizes else balloon_margin),
            front_y_base,
            sizes["front"],
        )
        if not _valid(front, protected, printable, gap):
            return None
        placed["front"] = front
        if "right" in sizes:
            right = _bounds(printable.min_x + right_left_pad, front.min_y, sizes["right"])
            if not _valid(right, (*protected, front), printable, gap):
                return None
            placed["right"] = right
        if "top" in sizes:
            top = _bounds(front.min_x, top_y_base, sizes["top"])
            if not _valid(top, (*protected, *placed.values()), printable, gap):
                return None
            placed["top"] = top
    for name in names:
        if name in placed:
            continue
        aligned_side = external and name == "left" and "front" in placed
        pref = tuple(
            item
            for item in _preferred(name, placed, sizes[name], gap, front_right_pad=front_right_pad)
            if _valid(item, (*protected, *placed.values()), printable, gap)
        )
        if not pref and (name == "left" or name.startswith("section")) and "front" in placed:
            # Try lifting placed orthographic group above right-hand title/BOM stack so 'left' keeps 高平齐!
            lift_dy = max(0.0, max(z.max_y for z in protected) + gap - placed["front"].min_y)
            # Rounding down can leave the side view just inside the required
            # clearance, causing a valid orthographic placement to be rejected.
            if not aligned_side:
                lift_dy = round(lift_dy * 2.0) / 2.0
            if lift_dy > 0.0:
                lifted = {k: Bounds(b.min_x, b.min_y + lift_dy, b.max_x, b.max_y + lift_dy) for k, b in placed.items()}
                if _cluster_valid(lifted, protected, printable, gap):
                    lifted_pref = tuple(
                        item
                        for item in _preferred(name, lifted, sizes[name], gap, front_right_pad=front_right_pad)
                        if _valid(item, (*protected, *lifted.values()), printable, gap)
                    )
                    if lifted_pref:
                        placed = lifted
                        pref = lifted_pref
        if aligned_side and not pref:
            # Grid slots move the side view independently. Instead let the
            # existing scale search retry the entire projection together.
            return None
        candidate = next(
            (
                item
                for item in (*pref, *_grid(printable, sizes[name], gap))
                if _valid(item, (*protected, *placed.values()), printable, gap)
                and ("front" not in placed or name != "left" or item.min_y == placed["front"].min_y)
                and ("front" not in placed or name != "bottom" or item.min_x == placed["front"].min_x)
            ),
            None,
        )
        if candidate is None:
            return None
        placed[name] = candidate

    placed = _balance_placed_views(placed, spec, printable, protected, gap, front_right_pad)
    # Remove the temporary reservation before deriving actual view transforms.
    for name, (dx, dy) in padding.items():
        box = placed[name]
        placed[name] = Bounds(box.min_x + dx, box.min_y + dy, box.max_x, box.max_y)
    return tuple(_view_layout(name, placed[name], sources[name], exact_sources[name], groups[name], scale, language=spec.sheet.title_block_language) for name in names)


def _balance_placed_views(
    placed: dict[str, Bounds],
    spec: DrawingSpec,
    printable: Bounds,
    protected: tuple[Bounds, ...],
    gap: float,
    front_right_pad: float,
) -> dict[str, Bounds]:
    """Lift and center the orthographic view group across the available sheet space."""
    if not placed:
        return placed

    has_pro_symbols = bool(spec.surface_finishes or spec.datums or spec.gdt_frames)
    max_gdt_per_view = max(
        [sum(1 for g in spec.gdt_frames if g.owner_view == vn) for vn in placed] or [0]
    )
    top_label_pad = max(25.0, 15.0 + 8.2 * max_gdt_per_view) if has_pro_symbols else 9.5
    max_view_y = max(b.max_y for b in placed.values())
    min_view_y = min(b.min_y for b in placed.values())
    bottom_extra = 12.0 * max(
        [
            sum(1 for d in spec.dimensions if (d.owner_view == vname or (d.owner_view is None and vname == "front")) and d.orientation in {None, "horizontal"})
            for vname in placed
        ]
        or [0]
    )
    visual_min_y = min_view_y - bottom_extra
    visual_max_y = max_view_y + top_label_pad
    dy_room = (printable.max_y - top_label_pad) - max_view_y
    if dy_room > 2.0:
        # Target slightly upper-centered sheet balance (like GB/T engineering blueprints)
        sheet_target_cy = printable.min_y + printable.height * (0.56 if "top" not in placed else 0.52)
        desired_dy = min(dy_room, max(0.0, sheet_target_cy - (visual_min_y + visual_max_y) / 2.0))
        # Also test lifting high enough to clear the right-hand title/BOM stack so 'left' can sit in upper-right
        stack_clear_dy = max(0.0, min(dy_room, max(z.max_y for z in protected) + gap - placed["front"].min_y)) if "front" in placed else 0.0
        candidates_dy = sorted(
            {
                round(desired_dy * 2.0) / 2.0,
                round(max(desired_dy, stack_clear_dy) * 2.0) / 2.0,
                round(dy_room * 0.65 * 2.0) / 2.0,
                round(dy_room * 0.4 * 2.0) / 2.0,
            },
            reverse=True,
        )
        for cand_dy in candidates_dy:
            if cand_dy <= 1.0 or cand_dy > dy_room + 1e-9:
                continue
            shifted = {
                k: Bounds(b.min_x, b.min_y + cand_dy, b.max_x, b.max_y + cand_dy)
                for k, b in placed.items()
            }
            if _cluster_valid(shifted, protected, printable, gap):
                placed = shifted
                break

    # Horizontal balancing: move left column away from raw left border & place 'left' cleanly in upper-right quadrant
    if "front" in placed and "right" not in placed:
        right_zone_min_x = min(z.min_x for z in protected)
        left_col_avail_max_x = right_zone_min_x - gap - front_right_pad
        cur_front = placed["front"]
        if left_col_avail_max_x > cur_front.max_x + 8.0:
            needs_balloons = spec.project.drawing_type == "assembly" and spec.parts_list and not is_external_assembly_bom(spec)
            balloon_pad = (8.0 * len(spec.parts_list) + 12.0) if needs_balloons else (16.0 if spec.datums else 0.0)
            ideal_front_cx = (printable.min_x + balloon_pad + left_col_avail_max_x) / 2.0
            want_dx = round(max(0.0, min(left_col_avail_max_x - cur_front.max_x, ideal_front_cx - cur_front.center[0])) * 2.0) / 2.0
            if want_dx > 2.0:
                shifted_x: dict[str, Bounds] = {}
                for k, b in placed.items():
                    shifted_x[k] = Bounds(b.min_x + want_dx, b.min_y, b.max_x + want_dx, b.max_y)
                if _cluster_valid(shifted_x, protected, printable, gap):
                    placed = shifted_x

    # Spread 'left' (side view) into upper-right quadrant above title/BOM block when 高平齐 aligned with front
    for side_key in ("left",):
        if side_key in placed and "front" in placed and abs(placed[side_key].min_y - placed["front"].min_y) < 1e-6:
            side_b = placed[side_key]
            side_right_margin = 24.0  # room for narrow horizontal dimension text or vertical dim on left view
            ur_min_x = max(placed["front"].max_x + gap + front_right_pad, min(z.min_x for z in protected))
            ur_max_x = printable.max_x - side_right_margin
            if ur_max_x - ur_min_x >= side_b.width:
                target_sx = round(((ur_min_x + ur_max_x - side_b.width) / 2.0) * 2.0) / 2.0
                if target_sx > side_b.min_x + 2.0:
                    cand_side = Bounds(target_sx, side_b.min_y, target_sx + side_b.width, side_b.max_y)
                    trial = dict(placed)
                    trial[side_key] = cand_side
                    if _cluster_valid(trial, protected, printable, gap):
                        placed = trial

    return placed


def _cluster_valid(placed: dict[str, Bounds], protected: tuple[Bounds, ...], printable: Bounds, gap: float) -> bool:
    items = list(placed.values())
    for idx, b in enumerate(items):
        others = (*protected, *items[:idx], *items[idx + 1 :])
        if not _valid(b, others, printable, gap):
            return False
    return True


def _entity_groups(spec: DrawingSpec, names: tuple[str, ...]) -> dict[str, tuple[int, ...]]:
    explicit = {name: tuple(indices) for name, indices in spec.geometry.view_entity_indices.items()}
    if explicit:
        return {name: explicit.get(name, ()) for name in names}
    default = "front" if "front" in names else (names[0] if names else "front")
    indices = tuple(range(len(spec.geometry.entities)))
    return {name: indices if name == default else () for name in names}


def _group_bounds(spec: DrawingSpec, indices: tuple[int, ...]) -> tuple[float, float, float, float] | None:
    entities = [spec.geometry.entities[index] for index in indices]
    if not entities:
        return None
    all_bounds = [_entity_envelope(entity) for entity in entities]
    return min(item[0] for item in all_bounds), min(item[1] for item in all_bounds), max(item[2] for item in all_bounds), max(item[3] for item in all_bounds)


def _entity_envelope(entity: object) -> tuple[float, float, float, float]:
    exact = _entity_exact_bounds(entity)
    epsilon = 0.0005
    return (
        exact.min_x - epsilon if exact.min_x == exact.max_x else exact.min_x,
        exact.min_y - epsilon if exact.min_y == exact.max_y else exact.min_y,
        exact.max_x + epsilon if exact.min_x == exact.max_x else exact.max_x,
        exact.max_y + epsilon if exact.min_y == exact.max_y else exact.max_y,
    )


def _exact_group_bounds(entities: list[object]) -> GeometryBounds:
    all_bounds = [_entity_exact_bounds(entity) for entity in entities]
    return GeometryBounds(min(item.min_x for item in all_bounds), min(item.min_y for item in all_bounds), max(item.max_x for item in all_bounds), max(item.max_y for item in all_bounds))


def _arc_span_points(
    center: tuple[float, float], radius: float, start_deg: float, ccw_sweep_deg: float,
) -> list[tuple[float, float]]:
    start = start_deg % 360.0
    angles = [start, (start + ccw_sweep_deg) % 360.0]
    for quadrant in (0.0, 90.0, 180.0, 270.0):
        if (quadrant - start) % 360.0 <= ccw_sweep_deg + 1e-12:
            angles.append(quadrant)
    quadrant_unit = {0.0: (1.0, 0.0), 90.0: (0.0, 1.0), 180.0: (-1.0, 0.0), 270.0: (0.0, -1.0)}
    return [
        (
            center[0] + radius * quadrant_unit[angle][0],
            center[1] + radius * quadrant_unit[angle][1],
        )
        if angle in quadrant_unit
        else (
            center[0] + radius * cos(radians(angle)),
            center[1] + radius * sin(radians(angle)),
        )
        for angle in angles
    ]


def _arc_span_bounds(center: tuple[float, float], radius: float, start_deg: float, ccw_sweep_deg: float) -> GeometryBounds:
    points = _arc_span_points(center, radius, start_deg, ccw_sweep_deg)
    values = min(point[0] for point in points), min(point[1] for point in points), max(point[0] for point in points), max(point[1] for point in points)
    return GeometryBounds(*(0.0 if abs(value) < 1e-12 else value for value in values))


def _projection_extrema(spec: DrawingSpec, view: ViewLayout, dim: Dimension) -> tuple[tuple[float, float], ...]:
    """Locate both ends on visible features, before centering or choosing dimension lanes."""
    if (spec.geometry.parameters.get("part_family") == "flange" and dim.kind == "diameter"
            and dim.orientation == "horizontal" and dim.owner_view == view.name):
        if (dim.param_key == "outer_diameter" and view.name == "top"
                and dim.target_entity_index in view.source_indices):
            rim = spec.geometry.entities[dim.target_entity_index]
            if isinstance(rim, (CircleEntity, CircularEntity)) and to_circular(rim).sweep == 360:
                cx, cy = rim.center
                left, right = (cx - rim.radius, cy), (cx + rim.radius, cy)
                return left, left, right, right
        if dim.param_key == "bolt_circle_diameter" and view.name == "front" and dim.target_entity_index is None:
            # The section has one vertical axis per cut bolt hole. Keep both
            # ends so the final dimension lane can select the exposed side.
            axes = []
            for index in view.source_indices:
                line = spec.geometry.entities[index]
                if isinstance(line, LineEntity) and line.layer == "CENTER" and line.start[0] == line.end[0]:
                    axes.append(line)
            axes.sort(key=lambda line: line.start[0])
            if len(axes) >= 2 and abs(axes[-1].start[0] - axes[0].start[0] - dim.value) < 1e-9:
                return axes[0].start, axes[0].end, axes[-1].start, axes[-1].end
    if (not spec.geometry.parameters.get("projected_from_3d_file") or dim.kind != "linear"
            or dim.target_entity_index is not None or dim.owner_view != view.name
            or dim.orientation not in {"horizontal", "vertical"}):
        return ()
    points = []
    for index in view.source_indices:
        entity = spec.geometry.entities[index]
        if entity.layer != "OUTLINE":
            continue
        if isinstance(entity, LineEntity):
            points.extend((entity.start, entity.end))
        elif isinstance(entity, PolylineEntity):
            points.extend(entity.vertices)
        elif isinstance(entity, (ArcEntity, CircleEntity, CircularEntity)):
            arc = to_circular(entity)
            points.extend(_arc_span_points(arc.center, arc.radius, arc.start_angle, arc.sweep))
        else:
            return ()
    if not points:
        return ()
    axis = 1 if dim.orientation == "vertical" else 0
    lo = min(p[axis] for p in points)
    hi = max(p[axis] for p in points)
    # The HLR projector publishes nominal spans to two decimal places.
    # Never replace a different measurement with the nearest drawn extent.
    if hi <= lo or abs(round(hi - lo, 2) - dim.value) > 1e-9:
        return ()
    result = []
    for value in (lo, hi):
        edge = [p for p in points if abs(p[axis] - value) <= 1e-9]
        result.extend((min(edge, key=lambda p: p[1 - axis]), max(edge, key=lambda p: p[1 - axis])))
    return tuple(result)


def _contour_exact_bounds(entity: ContourEntity) -> GeometryBounds:
    vertices = compile_contour(entity)
    xs: list[float] = []
    ys: list[float] = []
    count = len(vertices)
    for index, (x1, y1, bulge) in enumerate(vertices):
        x2, y2, _ = vertices[(index + 1) % count]
        xs.extend((x1, x2))
        ys.extend((y1, y2))
        if bulge == 0.0:
            continue
        dx, dy = x2 - x1, y2 - y1
        chord = hypot(dx, dy)
        ux, uy = dx / chord, dy / chord
        offset = chord * (1.0 / bulge - bulge) / 4.0
        cx = 0.5 * (x1 + x2) - uy * offset
        cy = 0.5 * (y1 + y2) + ux * offset
        radius = hypot(0.5 * chord, offset)
        sweep_deg = degrees(4.0 * atan(bulge))
        start_deg = degrees(atan2(y1 - cy, x1 - cx)) % 360.0
        ccw_start = start_deg if sweep_deg >= 0.0 else (start_deg + sweep_deg) % 360.0
        arc_bounds = _arc_span_bounds((cx, cy), radius, ccw_start, abs(sweep_deg))
        xs.extend((arc_bounds.min_x, arc_bounds.max_x))
        ys.extend((arc_bounds.min_y, arc_bounds.max_y))
    values = min(xs), min(ys), max(xs), max(ys)
    return GeometryBounds(*(0.0 if abs(value) < 1e-12 else value for value in values))


def _entity_exact_bounds(entity: object) -> GeometryBounds:
    if isinstance(entity, CircleEntity):
        return GeometryBounds(entity.center[0] - entity.radius, entity.center[1] - entity.radius, entity.center[0] + entity.radius, entity.center[1] + entity.radius)
    if isinstance(entity, CircularEntity):
        if entity.is_full_circle:
            return GeometryBounds(entity.center[0] - entity.radius, entity.center[1] - entity.radius, entity.center[0] + entity.radius, entity.center[1] + entity.radius)
        return _arc_span_bounds(entity.center, entity.radius, entity.start_angle, entity.sweep)
    if isinstance(entity, ContourEntity):
        return _contour_exact_bounds(entity)
    if isinstance(entity, ArcEntity):
        angles = [entity.start_angle, entity.end_angle]
        start, end = entity.start_angle % 360, entity.end_angle % 360
        for angle in (0, 90, 180, 270):
            if start <= end and start <= angle <= end or start > end and (angle >= start or angle <= end):
                angles.append(angle)
        points = [(entity.center[0] + entity.radius * cos(radians(angle)), entity.center[1] + entity.radius * sin(radians(angle))) for angle in angles]
        values = min(point[0] for point in points), min(point[1] for point in points), max(point[0] for point in points), max(point[1] for point in points)
        return GeometryBounds(*(0.0 if abs(value) < 1e-12 else value for value in values))
    if isinstance(entity, LineEntity): points = (entity.start, entity.end)
    elif isinstance(entity, PolylineEntity): points = tuple(entity.vertices)
    elif isinstance(entity, HatchEntity): points = tuple(entity.boundary)
    elif isinstance(entity, SplineEntity): points = tuple(entity.control_points)
    elif isinstance(entity, LeaderEntity):
        points = tuple(entity.vertices)
        min_x, min_y, max_x, max_y = min(point[0] for point in points), min(point[1] for point in points), max(point[0] for point in points), max(point[1] for point in points)
        return GeometryBounds(min_x - 2.0, min_y - 2.0, max_x + 2.0, max_y + 2.0)
    elif isinstance(entity, DimensionEntity):
        min_x, min_y, max_x, max_y = min(entity.start[0], entity.end[0]), min(entity.start[1], entity.end[1]), max(entity.start[0], entity.end[0]), max(entity.start[1], entity.end[1])
        text_height = 3.5
        text_width = max(1, len(entity.text or "<>")) * text_height
        pad = abs(entity.offset) + text_width + text_height * 2
        return GeometryBounds(min_x - pad, min_y - pad, max_x + pad, max_y + pad)
    elif isinstance(entity, TextEntity):
        text_width = len(entity.text) * entity.height
        descent = entity.height * 0.35
        corners = ((0.0, -descent), (text_width, -descent), (text_width, entity.height), (0.0, entity.height))
        rotation = radians(entity.rotation)
        points = tuple((entity.insert[0] + x * cos(rotation) - y * sin(rotation), entity.insert[1] + x * sin(rotation) + y * cos(rotation)) for x, y in corners)
    elif isinstance(entity, MTextEntity):
        lines = entity.text.replace("\\P", "\n").splitlines() or [""]
        capacity = max(1, int((entity.width or (max(map(len, lines)) * entity.height)) / entity.height))
        line_count = sum(max(1, ceil(len(line) / capacity)) for line in lines)
        width = entity.width or max(map(len, lines)) * entity.height
        descent = entity.height * 0.35
        line_height = entity.height * 1.42
        return GeometryBounds(entity.insert[0] - entity.height * 0.1, entity.insert[1] - line_count * line_height - descent, entity.insert[0] + width + entity.height * 0.1, entity.insert[1] + entity.height * 1.1)
    else: raise TypeError(f"unsupported entity: {entity!r}")
    min_x, min_y, max_x, max_y = min(point[0] for point in points), min(point[1] for point in points), max(point[0] for point in points), max(point[1] for point in points)
    return GeometryBounds(min_x, min_y, max_x, max_y)


def _view_size(spec: DrawingSpec, name: str, source: tuple[float, float, float, float] | None, scale: Decimal) -> tuple[float, float]:
    if source is not None:
        return _scaled(source[2] - source[0], scale), _scaled(source[3] - source[1], scale)
    configured = spec.geometry.parameters.get("view_sizes_mm", spec.geometry.parameters.get("view_sizes", {}))
    raw = configured.get(name) if isinstance(configured, dict) else None
    if isinstance(raw, dict): width, height = raw.get("width_mm", raw.get("width")), raw.get("height_mm", raw.get("height"))
    elif isinstance(raw, (list, tuple)) and len(raw) == 2: width, height = raw
    else: width, height = 80.0, 50.0
    if not isinstance(width, (int, float)) or not isinstance(height, (int, float)) or width <= 0 or height <= 0: raise ValueError(f"view size for {name} must contain positive width and height")
    return _scaled(float(width), scale), _scaled(float(height), scale)


def _view_layout(name: str, bounds: Bounds, source: tuple[float, float, float, float] | None, exact_source: GeometryBounds | None, source_indices: tuple[int, ...], scale: Decimal, *, language: str = "en") -> ViewLayout:
    numeric_scale = float(scale)
    translation = (bounds.min_x, bounds.min_y) if source is None else (bounds.min_x - source[0] * numeric_scale, bounds.min_y - source[1] * numeric_scale)
    geometry = None if exact_source is None else GeometryBounds(exact_source.min_x * numeric_scale + translation[0], exact_source.min_y * numeric_scale + translation[1], exact_source.max_x * numeric_scale + translation[0], exact_source.max_y * numeric_scale + translation[1])
    return ViewLayout(name, bounds, _view_label(name, language=language), source, geometry, source_indices, numeric_scale, translation, (_label_bounds(bounds),))


def _scaled(value: float, scale: Decimal) -> float:
    result = float(Decimal(str(value)) * scale)
    if not isfinite(result):
        raise _ScaleRepresentationError("scaled view size is not finite")
    return result


def _representable_scale(scale: Decimal) -> float:
    numeric = float(scale)
    if not isfinite(numeric) or numeric <= 0.0 or numeric < float_info.min:
        raise _ScaleRepresentationError("scale is outside the stable binary64 range")
    return numeric


def _unrepresentable_scale(requested_scale: str) -> LayoutOverflowError:
    return LayoutOverflowError(
        requested_scale,
        "representable-scale-required",
        reason="scale-not-representable",
    )


def _bounds(x: float, y: float, size: tuple[float, float]) -> Bounds:
    max_x, max_y = x + size[0], y + size[1]
    if max_x <= x or max_y <= y:
        raise _ScaleRepresentationError("scaled view size is below sheet-coordinate precision")
    return Bounds(x, y, max_x, max_y)
def _preferred(name: str, placed: dict[str, Bounds], size: tuple[float, float], gap: float, *, front_right_pad: float = 0.0) -> tuple[Bounds, ...]:
    front = placed.get("front")
    if front is None: return ()
    if name.startswith("section") or name == "left": return (_bounds(front.max_x + gap + front_right_pad, front.min_y, size),)
    if name == "bottom": return (_bounds(front.min_x, front.max_y + gap, size),)
    return ()
def _grid(printable: Bounds, size: tuple[float, float], gap: float) -> Iterable[Bounds]:
    y = printable.min_y
    while y + size[1] <= printable.max_y:
        x = printable.min_x
        while x + size[0] <= printable.max_x:
            yield _bounds(x, y, size); x += gap
        y += gap
def _valid(candidate: Bounds, occupied: tuple[Bounds, ...], printable: Bounds, gap: float) -> bool: return printable.contains(candidate) and all(candidate.clearance_to(item) + 1e-9 >= gap for item in occupied)
def _ordered_view_names(views: Iterable[str]) -> tuple[str, ...]:
    requested = tuple(dict.fromkeys(views)); return tuple([name for name in _VIEW_PRIORITY if name in requested] + sorted(name for name in requested if name not in _VIEW_PRIORITY))
def _view_label(name: str, *, language: str = "en") -> str:
    if language == "zh":
        zh_map = {
            "front": "主视图",
            "top": "俯视图",
            "bottom": "仰视图",
            "left": "左视图",
            "right": "右视图",
        }
        if name in zh_map:
            return zh_map[name]
        if name.startswith("section-"):
            section = name.removeprefix("section-").upper()
            return f"{section}-{section}剖视"
        return name.upper()
    if name.startswith("section-"):
        section = name.removeprefix("section-").upper()
        return f"SECTION {section}-{section}"
    return name.upper()


def _label_bounds(view: Bounds) -> Bounds:
    return Bounds(view.min_x, view.max_y + 4.0, view.max_x, view.max_y + 9.0)


def _use_part_material_cell(
    spec: DrawingSpec,
    title: Bounds,
    text_height: float,
    width_factor: float,
) -> bool:
    if spec.project.drawing_type != "part" or spec.requirements.material is None:
        return False
    mat_text = spec.requirements.material.text.strip()
    if not mat_text:
        return False
    mat_w = max(text_height, measure_text_width_mm(mat_text, text_height, width_factor=width_factor))
    title_w = max(text_height, measure_text_width_mm(spec.project.name, text_height, width_factor=width_factor))
    return mat_w <= 42.0 and title_w <= (title.width - 22.0 - 48.0 - 8.0)


def _grid_line(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    *,
    annotation_id: str,
    owner_zone: str,
    layer: str = "THIN",
) -> AnnotationLayout:
    eps = 1e-4
    min_x, max_x = sorted((x0, x1))
    min_y, max_y = sorted((y0, y1))
    if max_x - min_x < eps:
        min_x -= eps
        max_x += eps
    if max_y - min_y < eps:
        min_y -= eps
        max_y += eps
    return AnnotationLayout(
        "table-grid",
        "",
        Bounds(min_x, min_y, max_x, max_y),
        layer,
        points=((x0, y0), (x1, y1)),
        annotation_id=annotation_id,
        group_id=f"grid-{owner_zone}",
        owner_zone=owner_zone,
    )


def _cell_text(
    kind: str,
    text: str,
    cell_min_x: float,
    cell_min_y: float,
    cell_max_x: float,
    cell_max_y: float,
    height: float,
    *,
    style: str = "normal",
    width_factor: float = 1.0,
    annotation_id: str = "",
    owner_zone: str = "title",
) -> AnnotationLayout:
    identifier = annotation_id or kind
    width_mm = max(height, measure_text_width_mm(text, height, width_factor=width_factor))
    cx = (cell_min_x + cell_max_x) / 2.0
    cy = (cell_min_y + cell_max_y) / 2.0
    ins_x = cx - width_mm / 2.0
    ins_y = cy - height / 2.0
    return AnnotationLayout(
        kind,
        text,
        Bounds(ins_x, ins_y, ins_x + width_mm, ins_y + height),
        "TEXT",
        style=style,
        points=((ins_x, ins_y), (cx, cy)),
        annotation_id=identifier,
        group_id=identifier,
        owner_zone=owner_zone,
    )


def _annotation_layouts(spec: DrawingSpec, views: tuple[ViewLayout, ...], printable: Bounds, title: Bounds, notes: Bounds, parts: PartsListLayout, standard: DrawingStandard) -> tuple[AnnotationLayout, ...]:
    height = standard.text_styles["normal"].height_mm
    width_factor = standard.text_styles["normal"].width_factor
    title_style_spec = standard.text_styles.get("title", standard.text_styles["normal"])
    title_h = title_style_spec.height_mm
    title_wf = title_style_spec.width_factor
    is_zh = spec.sheet.title_block_language == "zh"
    inset = 0.02

    # 1. Outer frames: printable border, flush title block, and (only when assembly BOM non-empty) flush BOM frame
    frame_zones: list[tuple[Bounds, str]] = [(printable, "printable"), (title, "title")]
    if parts.rows:
        frame_zones.append((parts.bounds, "parts"))
    result: list[AnnotationLayout] = [
        AnnotationLayout("frame", "", bounds, "FRAME", annotation_id=f"frame-{zone}", group_id=f"frame-{zone}", owner_zone=zone)
        for bounds, zone in frame_zones
    ]

    # 2. GB/T Gridded Title Block (180 x 56 mm per GB/T 10609.1-2008 docked flush at bottom-right)
    tx0, ty0, tx1, ty1 = title.min_x, title.min_y, title.max_x, title.max_y
    y_mid = ty0 + 24.0
    x_lbl = tx0 + 22.0
    x_lower_split = tx0 + 84.0
    result.append(_grid_line(tx0 + inset, y_mid, tx1 - inset, y_mid, annotation_id="title-grid-h1", owner_zone="title"))
    result.append(_grid_line(x_lbl, y_mid, x_lbl, ty1 - inset, annotation_id="title-grid-v-lbl", owner_zone="title"))
    result.append(_grid_line(x_lower_split, ty0 + inset, x_lower_split, y_mid, annotation_id="title-grid-v-lower", owner_zone="title"))
    result.append(
        _cell_text(
            "title-label",
            "图名" if is_zh else "TITLE",
            tx0,
            y_mid,
            x_lbl,
            ty1,
            height,
            width_factor=width_factor,
            annotation_id="title-label",
            owner_zone="title",
        )
    )

    has_mat_cell = _use_part_material_cell(spec, title, height, width_factor)
    if has_mat_cell and spec.requirements.material is not None:
        x_mat = tx1 - 48.0
        y_mat_hdr = ty0 + 42.0
        result.append(_grid_line(x_mat, y_mid, x_mat, ty1 - inset, annotation_id="title-grid-v-mat", owner_zone="title"))
        result.append(_grid_line(x_mat, y_mat_hdr, tx1 - inset, y_mat_hdr, annotation_id="title-grid-h-mat", owner_zone="title"))
        result.append(
            _cell_text(
                "title-material",
                "材料" if is_zh else "MATL",
                x_mat,
                y_mat_hdr,
                tx1,
                ty1,
                height,
                width_factor=width_factor,
                annotation_id="title-material-label",
                owner_zone="title",
            )
        )
        result.append(
            _cell_text(
                "title-material",
                spec.requirements.material.text.strip(),
                x_mat,
                y_mid,
                tx1,
                y_mat_hdr,
                height,
                width_factor=width_factor,
                annotation_id="title-material",
                owner_zone="title",
            )
        )
        title_cell_min_x = x_lbl
        title_cell_max_x = x_mat
    else:
        title_cell_min_x = x_lbl
        title_cell_max_x = tx1

    title_cell_avail = (title_cell_max_x - title_cell_min_x) - 10.0
    use_large_title = (
        max(title_h, measure_text_width_mm(spec.project.name, title_h, width_factor=title_wf) * 2.4)
        <= title_cell_avail
    )
    chosen_title_style = "title" if (use_large_title and "title" in standard.text_styles) else "normal"
    chosen_title_h = title_h if chosen_title_style == "title" else height
    chosen_title_wf = title_wf if chosen_title_style == "title" else width_factor

    result.append(
        _cell_text(
            "title",
            spec.project.name,
            title_cell_min_x,
            y_mid,
            title_cell_max_x,
            ty1,
            chosen_title_h,
            style=chosen_title_style,
            width_factor=chosen_title_wf,
            annotation_id="title",
            owner_zone="title",
        )
    )
    dwg_text = (
        f"图号  {spec.project.drawing_number or '—'}"
        if is_zh
        else f"DWG NO.  {spec.project.drawing_number or '-'}"
    )
    scale_text = (
        f"比例 {spec.sheet.scale}   {spec.sheet.size}   毫米"
        if is_zh
        else f"SCALE {spec.sheet.scale}   {spec.sheet.size}   MM"
    )
    result.append(
        _cell_text(
            "drawing-number",
            dwg_text,
            tx0,
            ty0,
            x_lower_split,
            y_mid,
            height,
            width_factor=width_factor,
            annotation_id="drawing-number",
            owner_zone="title",
        )
    )
    result.append(
        _cell_text(
            "scale",
            scale_text,
            x_lower_split,
            ty0,
            tx1,
            y_mid,
            height,
            width_factor=width_factor,
            annotation_id="scale",
            owner_zone="title",
        )
    )

    # 3. GB/T Bottom-Up 4-Column BOM Table (only emitted when parts.rows is non-empty, docked flush on title.max_y)
    if parts.rows:
        px0, py0, px1, py1 = parts.bounds.min_x, parts.bounds.min_y, parts.bounds.max_x, parts.bounds.max_y
        col_x1 = px0 + 18.0
        col_x2 = px0 + 104.0
        col_x3 = px0 + 130.0
        for v_idx, vx in enumerate((col_x1, col_x2, col_x3), start=1):
            result.append(_grid_line(vx, py0 + inset, vx, py1 - inset, annotation_id=f"parts-grid-v{v_idx}", owner_zone="parts"))
        for r_idx in range(1, len(parts.rows) + 1):
            hy = py0 + r_idx * _TABLE_ROW_HEIGHT_MM
            result.append(_grid_line(px0 + inset, hy, px1 - inset, hy, annotation_id=f"parts-grid-h{r_idx}", owner_zone="parts"))

        # Top row = Header (序号 | 名称 | 件数 | 材料)
        hdr_y0 = py1 - _TABLE_ROW_HEIGHT_MM
        result += [
            _cell_text("parts-column", "序号" if is_zh else "ITEM", px0, hdr_y0, col_x1, py1, height, width_factor=width_factor, annotation_id="parts-column-item", owner_zone="parts"),
            _cell_text("parts-column", "名称" if is_zh else "DESCRIPTION", col_x1, hdr_y0, col_x2, py1, height, width_factor=width_factor, annotation_id="parts-column-description", owner_zone="parts"),
            _cell_text("parts-column", "件数" if is_zh else "QTY", col_x2, hdr_y0, col_x3, py1, height, width_factor=width_factor, annotation_id="parts-column-qty", owner_zone="parts"),
            _cell_text("parts-column", "材料" if is_zh else "MATL", col_x3, hdr_y0, px1, py1, height, width_factor=width_factor, annotation_id="parts-column-material", owner_zone="parts"),
        ]

        # Data rows grow bottom-up (row 1 directly above title block, row N below header)
        default_part_mat = spec.requirements.material.text.strip() if spec.requirements.material is not None and not is_external_assembly_bom(spec) else None
        for row in parts.rows:
            ry0 = py0 + (row.item_no - 1) * _TABLE_ROW_HEIGHT_MM
            ry1 = ry0 + _TABLE_ROW_HEIGHT_MM
            mat_label = row.material or default_part_mat or ("—" if is_zh else "-")
            if max(height, measure_text_width_mm(mat_label, height, width_factor=width_factor)) > 44.0:
                mat_label = "—" if is_zh else "-"
            result += [
                _cell_text("parts-row", str(row.item_no), px0, ry0, col_x1, ry1, height, width_factor=width_factor, annotation_id=f"parts-{row.item_no}-item", owner_zone="parts"),
                _cell_text("parts-row", row.item, col_x1, ry0, col_x2, ry1, height, width_factor=width_factor, annotation_id=f"parts-{row.item_no}-description", owner_zone="parts"),
                _cell_text("parts-row", str(row.quantity), col_x2, ry0, col_x3, ry1, height, width_factor=width_factor, annotation_id=f"parts-{row.item_no}-qty", owner_zone="parts"),
                _cell_text("parts-row", mat_label, col_x3, ry0, px1, ry1, height, width_factor=width_factor, annotation_id=f"parts-{row.item_no}-material", owner_zone="parts"),
            ]

    # 4. Borderless Technical Notes (only emitted when notes or free annotations exist)
    if spec.requirements.technical_notes or spec.annotations:
        result.append(
            _text(
                "notes-header",
                "技术要求" if is_zh else "TECHNICAL NOTES",
                notes.min_x + 2,
                notes.max_y - 8,
                height,
                width_factor=width_factor,
                annotation_id="notes-header",
                owner_zone="technical",
            )
        )
        result += [
            _text(
                "technical-note",
                note.text,
                notes.min_x + 2,
                notes.max_y - 8 - index * _TEXT_LINE_HEIGHT_MM,
                height,
                width_factor=width_factor,
                annotation_id=f"technical-note-{index}",
                owner_zone="technical",
            )
            for index, note in enumerate(spec.requirements.technical_notes, 1)
        ]

    # 5. Orthographic View Labels, Dimensions, Free Annotations & Assembly Balloons
    gdt_counts_above: dict[str, int] = {}
    if views and spec.gdt_frames:
        views_lookup = {v.name: v for v in views}
        for gdt in spec.gdt_frames:
            gv = views_lookup.get(gdt.owner_view, views[0])
            next_cnt = gdt_counts_above.get(gv.name, 0) + 1
            if gv.bounds.max_y + 5.0 + height + next_cnt * 8.0 < printable.max_y - 1.0:
                gdt_counts_above[gv.name] = next_cnt

    result += [
        _text(
            "view-label",
            view.label,
            view.bounds.center[0],
            (view.bounds.max_y + 5.0 + gdt_counts_above[view.name] * 8.0)
            if view.name in gdt_counts_above
            else (view.bounds.max_y + 4.0),
            height,
            width_factor=width_factor,
            annotation_id=f"view-label-{view.name}",
            owner_view=view.name,
        )
        for view in views
    ]
    if views:
        front = views[0]
        views_by_name = {v.name: v for v in views}
        lane_counts: dict[tuple[str, str], int] = {}
        for index, dimension in enumerate(spec.dimensions, 1):
            result.append(
                _dimension_layout(
                    index,
                    dimension,
                    spec,
                    views_by_name,
                    front,
                    standard,
                    lane_counts,
                    printable=printable,
                    protected=(title, notes, parts.bounds),
                )
            )
            # Keep the caption above any shaft dimension placed at the free end.
            ann = result[-1]
            if ann.shaft_diameter and ann.dim_kind == "aligned":
                view = views_by_name[ann.owner_view]
                if ann.points[1][1] > view.bounds.max_y:
                    label_id = f"view-label-{view.name}"
                    pos = next(i for i, item in enumerate(result) if item.annotation_id == label_id)
                    result[pos] = _text(
                        "view-label", view.label, view.bounds.center[0], ann.bounds.max_y + 4.0, height,
                        width_factor=width_factor, annotation_id=label_id, owner_view=view.name,
                    )
        for index, annotation in enumerate(spec.annotations):
            group = f"free-{index + 1}"
            y = notes.min_y + 2 + index * _TEXT_LINE_HEIGHT_MM
            result += [_text("annotation", annotation.text, notes.min_x + 2, y, height, width_factor=width_factor, annotation_id=f"{group}-text", group_id=group, owner_zone="technical"), AnnotationLayout("leader", "", Bounds(notes.min_x + 2, y, notes.min_x + 12, y + 4), "DIM", points=((notes.min_x + 2, y), (notes.min_x + 12, y + 4)), annotation_id=f"{group}-leader", group_id=group, owner_zone="technical")]
        balloon_rows = () if is_external_assembly_bom(spec) else parts.rows
        for row in balloon_rows:
            group = f"balloon-{row.item_no}"
            center = (front.bounds.min_x - 8 - (row.item_no - 1) * 8, front.bounds.max_y - 8)
            result += [AnnotationLayout("balloon", str(row.item_no), Bounds(center[0] - 3.5, center[1] - 3.5, center[0] + 3.5, center[1] + 3.5), "DIM", points=(center,), radius=3.5, annotation_id=f"{group}-circle", group_id=group, owner_view=front.name, allowed_contact=("own-balloon-text", "own-leader")), _text("balloon-text", str(row.item_no), center[0] - 1, center[1] - 1.5, height, width_factor=width_factor, annotation_id=f"{group}-text", group_id=group, owner_view=front.name, allowed_contact=("own-balloon",)), AnnotationLayout("leader", "", Bounds(min(center[0], front.bounds.min_x), center[1] - 0.001, max(center[0], front.bounds.min_x), center[1] + 0.001), "DIM", points=(center, (front.bounds.min_x, center[1])), annotation_id=f"{group}-leader", group_id=group, owner_view=front.name, allowed_contact=("own-balloon", "own-view-endpoint"))]
        result += _engineering_symbol_layouts(
            spec,
            views_by_name,
            front,
            printable,
            height,
            width_factor,
            is_zh=is_zh,
            existing_annotations=result,
        )
    return tuple(result)


def _view_outline_sheet_bounds(
    spec: DrawingSpec,
    view: ViewLayout,
) -> tuple[Bounds, tuple[float, ...], tuple[float, ...]]:
    """Return exact OUTLINE-only sheet bounds plus vertical/horizontal CENTER line coordinates in sheet space."""
    outline_ents = [
        spec.geometry.entities[i]
        for i in view.source_indices
        if 0 <= i < len(spec.geometry.entities) and spec.geometry.entities[i].layer == "OUTLINE"
    ]
    tx, ty = view.translation
    sc = view.scale
    if outline_ents:
        eb = _exact_group_bounds(outline_ents)
        ob = Bounds(eb.min_x * sc + tx, eb.min_y * sc + ty, eb.max_x * sc + tx, eb.max_y * sc + ty)
    else:
        ob = view.bounds

    vert_cx: list[float] = []
    horiz_cy: list[float] = []
    for i in view.source_indices:
        if not (0 <= i < len(spec.geometry.entities)):
            continue
        ent = spec.geometry.entities[i]
        if ent.layer == "CENTER" and isinstance(ent, LineEntity):
            x0, y0 = ent.start[0] * sc + tx, ent.start[1] * sc + ty
            x1, y1 = ent.end[0] * sc + tx, ent.end[1] * sc + ty
            if abs(x0 - x1) < 1e-4 and abs(y1 - y0) > 1.0:
                vert_cx.append(x0)
            elif abs(y0 - y1) < 1e-4 and abs(x1 - x0) > 1.0:
                horiz_cy.append(y0)
    return ob, tuple(vert_cx), tuple(horiz_cy)


def _pick_clear_x(
    min_x: float,
    max_x: float,
    preferred_x: float,
    avoid_xs: tuple[float, ...],
    clearance: float = 2.8,
) -> float:
    if max_x <= min_x:
        return min_x
    base = min(max(preferred_x, min_x), max_x)
    candidates = [
        base,
        *(base + step for step in (2.5, -2.5, 5.0, -5.0, 8.0, -8.0, 12.0, -12.0) if min_x <= base + step <= max_x),
    ]
    for cand in candidates:
        if all(abs(cand - ax) >= clearance for ax in avoid_xs):
            return cand
    return base


def _engineering_symbol_layouts(
    spec: DrawingSpec,
    views_by_name: dict[str, ViewLayout],
    default_view: ViewLayout,
    printable: Bounds,
    text_h: float,
    width_factor: float,
    *,
    is_zh: bool,
    existing_annotations: Iterable[AnnotationLayout] = (),
) -> list[AnnotationLayout]:
    """Plan collision-free GB/T 131-2006 surface roughness, GB/T 1182 datum, and leader-equipped GD&T frames."""
    out: list[AnnotationLayout] = []
    prior = [a for a in existing_annotations if a.kind != "frame"]
    s30 = 0.5773502691896257
    sym_h = min(2.6, text_h * 0.80)
    gdt_owner_views = {g.owner_view for g in spec.gdt_frames}

    # 1. Surface roughness symbols (GB/T 131-2006 horizontal-shelf symbol: zero line crossing text, tip flush on OUTLINE!)
    local_sf_idx = 0
    for idx, sf in enumerate(spec.surface_finishes, start=1):
        mode_tag = "machined" if sf.machining_required else "unmachined"
        if sf.is_general:
            prefix = "其余" if is_zh else "REST"
            pref_w = max(text_h * 1.8, measure_text_width_mm(prefix, text_h, width_factor=width_factor) * 1.45)
            val_w = max(sym_h * 1.8, measure_text_width_mm(sf.value, sym_h, width_factor=width_factor) * 1.45)
            h1, h2 = 3.8, 7.8
            shelf_len = val_w + 2.2
            right_span = h2 * s30 + shelf_len
            tx = printable.max_x - right_span - 5.0
            ty = printable.max_y - max(h2, text_h + 3.0) - 4.5
            b_min_x = tx - h1 * s30 - pref_w - 2.6
            b_max_x = tx + right_span + 0.8
            b_min_y = ty - 0.2
            b_max_y = ty + max(h2, h1 - 0.8 + text_h) + 0.8
            if b_min_x > printable.min_x + 4.0 and b_min_y > printable.min_y + 4.0:
                out.append(
                    AnnotationLayout(
                        "surface-roughness",
                        f"{prefix}|{sf.value}",
                        Bounds(b_min_x, b_min_y, b_max_x, b_max_y),
                        "DIM",
                        points=((tx, ty), (shelf_len, sym_h)),
                        annotation_id=f"roughness-{idx}",
                        group_id=f"roughness-{idx}",
                        dim_kind=f"general-{mode_tag}",
                    )
                )
            continue

        v = views_by_name.get(sf.owner_view or default_view.name, default_view)
        ob, vert_cx, horiz_cy = _view_outline_sheet_bounds(spec, v)
        local_sf_idx += 1
        h1, h2 = 3.2, 6.8
        val_w = max(sym_h * 1.8, measure_text_width_mm(sf.value, sym_h, width_factor=width_factor) * 1.45)
        shelf_len = val_w + 2.0
        sym_right_span = h2 * s30 + shelf_len + 0.6
        lbl_half_w = max(text_h, measure_text_width_mm(v.label, text_h, width_factor=width_factor)) / 2.0 + 3.0

        # Place flush on top OUTLINE edge of view (ty == ob.max_y, 0.00 mm gap!), avoiding CENTER lines & view-label
        left_x_min = ob.min_x + h1 * s30 + 1.8
        left_x_max = min(ob.max_x - sym_right_span - 1.0, v.bounds.center[0] - lbl_half_w - sym_right_span)
        tx_cand = _pick_clear_x(left_x_min, left_x_max, left_x_min + 2.0, vert_cx, clearance=2.8)
        if (
            sf.placement == "top-left"
            and v.name not in gdt_owner_views
            and left_x_max >= left_x_min
            and (ob.max_y + h2 + 0.6 < printable.max_y - 1.0)
        ):
            ty = ob.max_y
            out.append(
                AnnotationLayout(
                    "surface-roughness",
                    sf.value,
                    Bounds(tx_cand - h1 * s30 - 0.3, ty - 0.05, tx_cand + sym_right_span, ty + h2 + 0.4),
                    "DIM",
                    points=((tx_cand, ty), (shelf_len, sym_h)),
                    annotation_id=f"roughness-{idx}",
                    group_id=f"roughness-{idx}",
                    owner_view=v.name,
                    allowed_contact=("own-view-endpoint",),
                    dim_kind=f"top-{mode_tag}",
                )
            )
        elif ob.min_x - (sym_right_span + h1 * s30 + 3.5) > printable.min_x + 2.0:
            # Place on horizontal leader shelf touching exact left OUTLINE contour edge (ob.min_x)
            shelf_x = ob.min_x
            raw_sy = ob.min_y + ob.height * (0.72 if local_sf_idx == 1 else 0.52)
            shelf_y = raw_sy + 3.0 if any(abs(raw_sy - cy) < 2.2 for cy in horiz_cy) else raw_sy
            tx = shelf_x - sym_right_span - 1.6
            ty = shelf_y
            out.append(
                AnnotationLayout(
                    "surface-roughness",
                    sf.value,
                    Bounds(tx - h1 * s30 - 0.6, ty - 0.8, shelf_x + 0.05, ty + h2 + 0.4),
                    "DIM",
                    points=((tx, ty), (shelf_len, sym_h), (shelf_x, shelf_y)),
                    annotation_id=f"roughness-{idx}",
                    group_id=f"roughness-{idx}",
                    owner_view=v.name,
                    allowed_contact=("own-view-endpoint",),
                    dim_kind=f"shelf-{mode_tag}",
                )
            )

    # 2. Datum feature symbols ([A], [B], [C]) flush on OUTLINE edges without mutual collision
    used_left_datum_ys: dict[str, list[float]] = {}
    view_list_ordered = list(views_by_name.values()) or [default_view]
    for idx, dat in enumerate(spec.datums, start=1):
        cand_views = [views_by_name.get(dat.owner_view, default_view), *[vv for vv in view_list_ordered if vv.name != dat.owner_view]]
        placed_datum = False
        box_size = 6.2
        total_span = 6.2 + box_size
        prefer_right_datum = (
            dat.placement == "right-center"
            or spec.geometry.parameters.get("preferred_leader_side") == "right"
        )
        side_order = ("right", "left") if prefer_right_datum else ("left", "right")
        for cv in cand_views:
            ob, _, horiz_cy = _view_outline_sheet_bounds(spec, cv)
            prev_ys = used_left_datum_ys.setdefault(cv.name, [])
            for d_side in side_order:
                if d_side == "left":
                    ax_left = ob.min_x
                    if ax_left - total_span > printable.min_x + 1.5:
                        for frac in (0.25, 0.56, 0.14, 0.82):
                            cand_ay = ob.min_y + ob.height * frac
                            if any(abs(cand_ay - cy) < 2.2 for cy in horiz_cy):
                                cand_ay += 2.6
                            if (
                                ob.min_y + 1.5 <= cand_ay <= ob.max_y - 1.5
                                and all(abs(cand_ay - py) >= box_size + 1.8 for py in prev_ys)
                                and all(
                                    not Bounds(ax_left - total_span - 0.2, cand_ay - box_size / 2.0 - 0.1, ax_left + 0.05, cand_ay + box_size / 2.0 + 0.1).intersects(existing.bounds)
                                    for existing in (*prior, *out)
                                )
                            ):
                                prev_ys.append(cand_ay)
                                out.append(
                                    AnnotationLayout(
                                        "datum-symbol",
                                        dat.letter.strip()[:2],
                                        Bounds(ax_left - total_span - 0.2, cand_ay - box_size / 2.0 - 0.1, ax_left + 0.05, cand_ay + box_size / 2.0 + 0.1),
                                        "DIM",
                                        points=((ax_left, cand_ay),),
                                        annotation_id=f"datum-{idx}",
                                        group_id=f"datum-{idx}",
                                        owner_view=cv.name,
                                        allowed_contact=("own-view-endpoint",),
                                        dim_kind="left",
                                    )
                                )
                                placed_datum = True
                                break
                else:
                    ax_right = ob.max_x
                    if ax_right + total_span < printable.max_x - 1.5:
                        for r_frac in (0.28, 0.62, 0.16, 0.78):
                            cand_ay = ob.min_y + ob.height * r_frac
                            if any(abs(cand_ay - cy) < 2.2 for cy in horiz_cy):
                                cand_ay += 2.6
                            if not (ob.min_y + 1.5 <= cand_ay <= ob.max_y - 1.5):
                                continue
                            cand_b = Bounds(ax_right - 0.05, cand_ay - box_size / 2.0 - 0.1, ax_right + total_span + 0.2, cand_ay + box_size / 2.0 + 0.1)
                            if all(not cand_b.intersects(existing.bounds) for existing in (*prior, *out)):
                                prev_ys.append(cand_ay)
                                out.append(
                                    AnnotationLayout(
                                        "datum-symbol",
                                        dat.letter.strip()[:2],
                                        cand_b,
                                        "DIM",
                                        points=((ax_right, cand_ay),),
                                        annotation_id=f"datum-{idx}",
                                        group_id=f"datum-{idx}",
                                        owner_view=cv.name,
                                        allowed_contact=("own-view-endpoint",),
                                        dim_kind="right",
                                    )
                                )
                                placed_datum = True
                                break
                if placed_datum:
                    break
            if placed_datum:
                break

    # 3. GD&T Feature Control Frames ([◎ | ⌀0.02 | A]) BELOW view-label, with non-crossing orthogonal leaders + arrowheads!
    max_gdt_per_view: dict[str, int] = {}
    for gdt_item in spec.gdt_frames:
        gv_chk = views_by_name.get(gdt_item.owner_view, default_view)
        nxt = max_gdt_per_view.get(gv_chk.name, 0) + 1
        if gv_chk.bounds.max_y + 5.0 + text_h + nxt * 8.0 < printable.max_y - 1.0:
            max_gdt_per_view[gv_chk.name] = nxt

    per_view_gdt_idx: dict[str, int] = {}
    for idx, gdt in enumerate(spec.gdt_frames, start=1):
        v = views_by_name.get(gdt.owner_view, default_view)
        v_stack_idx = per_view_gdt_idx.get(v.name, 0)
        if v_stack_idx >= max_gdt_per_view.get(v.name, 0):
            continue
        per_view_gdt_idx[v.name] = v_stack_idx + 1
        ob, vert_cx, _ = _view_outline_sheet_bounds(spec, v)
        box_h = 5.8
        tol_w = max(12.2, measure_text_width_mm(gdt.tolerance, sym_h, width_factor=width_factor) * 1.45 + 3.8)
        ref_count = len(gdt.datum_refs)
        frame_w = box_h + tol_w + ref_count * box_h
        fy0 = max(v.bounds.max_y, ob.max_y) + 4.0 + v_stack_idx * (box_h + 2.2)
        pref_fx0 = v.bounds.center[0] - frame_w * 0.25 + v_stack_idx * 2.0
        fx0 = max(printable.min_x + 8.0, min(pref_fx0, printable.max_x - frame_w - 3.0))
        elbow_pref = max(ob.min_x + 2.5, min(ob.max_x - 2.5, fx0 - 4.2 - v_stack_idx * 4.5))
        if elbow_pref > fx0 - 2.0:
            leader_side = 1.0
            x_target = _pick_clear_x(
                max(ob.min_x + 2.5, fx0 + frame_w + 2.2 + v_stack_idx * 4.0),
                max(ob.max_x - 2.5, fx0 + frame_w + 4.5 + v_stack_idx * 4.0),
                min(ob.max_x - 3.0, fx0 + frame_w + 4.2 + v_stack_idx * 4.0),
                vert_cx,
                clearance=2.2,
            )
        else:
            leader_side = -1.0
            x_target = _pick_clear_x(
                ob.min_x + 2.2,
                min(ob.max_x - 2.2, fx0 - 2.2 - v_stack_idx * 3.5),
                elbow_pref,
                vert_cx,
                clearance=2.2,
            )
        y_target = ob.max_y
        b_min_x = min(fx0, x_target - 1.1) - 0.2
        b_max_x = max(fx0 + frame_w, x_target + 1.1) + 0.2
        b_min_y = min(fy0, y_target) - 0.05
        b_max_y = fy0 + box_h + 0.2
        if fy0 + box_h < printable.max_y - 4.5 and b_min_x > printable.min_x + 1.0 and b_max_x < printable.max_x - 1.0:
            payload_str = "|".join([gdt.symbol, gdt.tolerance, *gdt.datum_refs])
            out.append(
                AnnotationLayout(
                    "gdt-frame",
                    payload_str,
                    Bounds(b_min_x, b_min_y, b_max_x, b_max_y),
                    "DIM",
                    points=((fx0, fy0), (tol_w, box_h), (x_target, y_target), (leader_side, 0.0)),
                    annotation_id=f"gdt-{idx}",
                    group_id=f"gdt-{idx}",
                    owner_view=v.name,
                    allowed_contact=("own-view-endpoint",),
                )
            )
    return out


def format_spec_dimension_label(dimension: object, spec: DrawingSpec | None = None) -> str:
    """Format dimension callout preserving `⌀` prefix, ISO 286 zone code, and `linear_dimension_decimals`."""
    raw_prefix = getattr(dimension, "prefix", None)
    orient = getattr(dimension, "orientation", None)
    dkind = getattr(dimension, "kind", "")
    up_v = getattr(dimension, "tolerance_upper", None)
    lo_v = getattr(dimension, "tolerance_lower", None)
    lin_dec = _extract_linear_dimension_decimals(spec)
    is_linear_dim = dkind == "linear" and orient not in {"diameter", "radius"}
    is_legacy = (
        getattr(dimension, "owner_view", None) is None
        and getattr(dimension, "target_entity_index", None) is None
        and orient is None
        and raw_prefix is None
        and up_v is None
        and lo_v is None
    )
    iso_zone: str | None = None
    if spec is not None:
        iso_map = spec.geometry.parameters.get("iso_tolerance_zones")
        pkey = getattr(dimension, "param_key", None)
        if pkey == SHAFT_KEY and spec.geometry.parameters.get("projected_from_3d_file"):
            # Match the DXF's two decimal places even past six significant digits.
            return "⌀" + f"{float(getattr(dimension, 'value')):.2f}".rstrip("0").rstrip(".")
        if isinstance(iso_map, dict) and pkey and str(pkey) in iso_map:
            iso_zone = str(iso_map[str(pkey)]).strip() or None

    if is_legacy and iso_zone is None and not (is_linear_dim and lin_dec is not None):
        return str(dimension.format_label())

    if raw_prefix is None:
        if orient == "diameter" or dkind == "diameter":
            auto_prefix = "⌀"
        elif orient == "radius" or dkind == "radius":
            auto_prefix = "R"
        else:
            auto_prefix = ""
    else:
        auto_prefix = str(raw_prefix)
        if dkind == "diameter" and "⌀" not in auto_prefix and "∅" not in auto_prefix and "Φ" not in auto_prefix:
            auto_prefix = f"{auto_prefix}⌀"

    val_v = float(getattr(dimension, "value"))
    sfx = getattr(dimension, "suffix", None) or ""
    nom_txt = f"{val_v:.{lin_dec}f}" if (is_linear_dim and lin_dec is not None) else f"{val_v:g}"

    if iso_zone and up_v is not None and lo_v is not None:
        up_s = "0" if abs(float(up_v)) <= 1e-9 else (f"+{float(up_v):g}" if float(up_v) > 0 else f"{float(up_v):g}")
        lo_s = "0" if abs(float(lo_v)) <= 1e-9 else (f"+{float(lo_v):g}" if float(lo_v) > 0 else f"{float(lo_v):g}")
        return f"{auto_prefix}{nom_txt}{iso_zone}({up_s}/{lo_s}){sfx}"

    if is_linear_dim and lin_dec is not None:
        if up_v is not None and lo_v is not None:
            f_up, f_lo = float(up_v), float(lo_v)
            if f_up > 1e-9 and abs(f_up + f_lo) <= 1e-9:
                return f"{auto_prefix}{nom_txt}±{f_up:g}{sfx}"
            up_s = "0" if abs(f_up) <= 1e-9 else (f"+{f_up:g}" if f_up > 0 else f"{f_up:g}")
            lo_s = "0" if abs(f_lo) <= 1e-9 else (f"+{f_lo:g}" if f_lo > 0 else f"{f_lo:g}")
            return f"{auto_prefix}{nom_txt}({up_s}/{lo_s}){sfx}"
        return f"{auto_prefix}{nom_txt}{sfx}"

    formatted = str(dimension.format_label())
    if dkind == "diameter" and "⌀" not in formatted and "∅" not in formatted and "Φ" not in formatted:
        return f"⌀{formatted}"
    return formatted


def _segment_intersects_bounds(
    p0: tuple[float, float],
    p1: tuple[float, float],
    box: Bounds,
    pad: float = 0.25,
) -> bool:
    min_x, min_y = box.min_x - pad, box.min_y - pad
    max_x, max_y = box.max_x + pad, box.max_y + pad
    x0, y0 = p0
    x1, y1 = p1
    dx, dy = x1 - x0, y1 - y0
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, x0 - min_x), (dx, max_x - x0), (-dy, y0 - min_y), (dy, max_y - y0)):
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


def _spec_outline_entity_hits_box(entity: object, view: ViewLayout, box: Bounds, pad: float = 0.35) -> bool:
    if getattr(entity, "layer", "") != "OUTLINE":
        return False
    sc = view.scale
    tx, ty = view.translation
    if isinstance(entity, CircleEntity) or (isinstance(entity, CircularEntity) and entity.is_full_circle):
        cx = entity.center[0] * sc + tx
        cy = entity.center[1] * sc + ty
        r = entity.radius * sc
        nx = min(max(cx, box.min_x), box.max_x)
        ny = min(max(cy, box.min_y), box.max_y)
        d_min = hypot(cx - nx, cy - ny)
        d_max = max(
            hypot(cx - bx, cy - by)
            for bx in (box.min_x, box.max_x)
            for by in (box.min_y, box.max_y)
        )
        return d_min <= r + pad and d_max >= r - pad
    if isinstance(entity, (ArcEntity, CircularEntity)):
        cx = entity.center[0] * sc + tx
        cy = entity.center[1] * sc + ty
        r = entity.radius * sc
        start_deg = float(entity.start_angle)
        sweep_deg = float(entity.sweep) if isinstance(entity, CircularEntity) else ((float(entity.end_angle) - start_deg) % 360.0 or 360.0)
        steps = max(8, int(ceil(abs(sweep_deg) / 6.0)))
        pts = [
            (cx + r * cos(radians(start_deg + sweep_deg * k / steps)), cy + r * sin(radians(start_deg + sweep_deg * k / steps)))
            for k in range(steps + 1)
        ]
        return any(_segment_intersects_bounds(pts[i], pts[i + 1], box, pad=pad) for i in range(len(pts) - 1))
    if isinstance(entity, LineEntity):
        p0 = (entity.start[0] * sc + tx, entity.start[1] * sc + ty)
        p1 = (entity.end[0] * sc + tx, entity.end[1] * sc + ty)
        return _segment_intersects_bounds(p0, p1, box, pad=pad)
    if isinstance(entity, PolylineEntity):
        verts = [(v[0] * sc + tx, v[1] * sc + ty) for v in entity.vertices]
        if len(verts) < 2:
            return False
        segs = list(zip(verts, verts[1:]))
        if entity.closed and len(verts) >= 3:
            segs.append((verts[-1], verts[0]))
        return any(_segment_intersects_bounds(a, b, box, pad=pad) for a, b in segs)
    if isinstance(entity, ContourEntity):
        verts_c = compile_contour(entity)
        pts_c = [(v[0] * sc + tx, v[1] * sc + ty) for v in verts_c]
        if len(pts_c) >= 2:
            segs_c = [*zip(pts_c, pts_c[1:]), (pts_c[-1], pts_c[0])]
            return any(_segment_intersects_bounds(a, b, box, pad=pad) for a, b in segs_c)
    return False


def _estimate_radial_mtext_box(
    cx: float,
    cy: float,
    r_sheet: float,
    angle_deg: float,
    extra_dist: float,
    label: str,
    text_h: float,
    orientation: str,
) -> Bounds:
    tw = max(text_h * 2.1, measure_text_width_mm(label, text_h) + 2.0)
    th = text_h * 1.55
    if extra_dist > 1e-6:
        rad = radians(angle_deg)
        lx = cx + (r_sheet + extra_dist) * cos(rad)
        ly = cy + (r_sheet + extra_dist) * sin(rad)
        # Account for ezdxf `dimtmove=1, dimtoh=1` horizontal dogleg shelf + MTEXT width
        x_left = (lx - tw - 4.0) if cos(rad) < 0 else (lx - 1.5)
        x_right = (lx + tw + 4.0) if cos(rad) >= 0 else (lx + 1.5)
        return Bounds(x_left, ly - th - 1.5, x_right, ly + th + 3.8)
    eff_ang = angle_deg + 180.0 if orientation == "diameter" else angle_deg
    rad = radians(eff_ang)
    # Match ezdxf default radial MTEXT span `[r + 2.5 .. r + 2.5 + tw + 4.0]`
    r_near = r_sheet + 2.2
    r_far = r_sheet + 5.5 + tw
    p_near = (cx + r_near * cos(rad), cy + r_near * sin(rad))
    p_far = (cx + r_far * cos(rad), cy + r_far * sin(rad))
    return Bounds(
        min(p_near[0], p_far[0]) - 0.35 * tw,
        min(p_near[1], p_far[1]) - 0.55 * th,
        max(p_near[0], p_far[0]) + 0.35 * tw,
        max(p_near[1], p_far[1]) + 0.55 * th,
    )


def _dimension_layout(
    index: int,
    dimension: object,
    spec: DrawingSpec,
    views_by_name: dict[str, ViewLayout],
    default_view: ViewLayout,
    standard: DrawingStandard,
    lane_counts: dict[tuple[str, str], int],
    *,
    printable: Bounds | None = None,
    protected: tuple[Bounds, ...] = (),
) -> AnnotationLayout:
    band = standard.dimension.gap_mm + standard.dimension.text_height_mm + standard.dimension.arrow_size_mm
    label = format_spec_dimension_label(dimension, spec)
    is_legacy = (
        dimension.owner_view is None
        and dimension.target_entity_index is None
        and dimension.orientation is None
        and dimension.prefix is None
        and dimension.tolerance_upper is None
        and dimension.tolerance_lower is None
    )
    if is_legacy:
        lane_key = (default_view.name, "bottom")
        lane = lane_counts.get(lane_key, 0) + 1
        lane_counts[lane_key] = lane
        y = default_view.bounds.min_y - band * lane
        return AnnotationLayout(
            "dimension",
            label,
            Bounds(default_view.bounds.min_x, y, default_view.bounds.max_x, y + band),
            "DIM",
            points=((default_view.bounds.min_x, default_view.bounds.min_y), (default_view.bounds.max_x, y + standard.dimension.gap_mm)),
            annotation_id=f"dimension-{index}",
            group_id=f"dimension-{index}",
            owner_view=default_view.name,
            allowed_contact=("own-view-endpoint",),
            dim_kind="aligned",
        )

    view = views_by_name.get(dimension.owner_view or "", default_view)
    if dimension.owner_view is None and dimension.target_entity_index is not None:
        for cand_view in views_by_name.values():
            if dimension.target_entity_index in cand_view.source_indices:
                view = cand_view
                break

    target_entity = (
        spec.geometry.entities[dimension.target_entity_index]
        if dimension.target_entity_index is not None
        else None
    )
    orientation = dimension.orientation or "horizontal"
    shaft = getattr(dimension, "param_key", None) == SHAFT_KEY and bool(spec.geometry.parameters.get("projected_from_3d_file"))
    side, shaft_edges = None, ()
    if shaft:
        proof = spec.geometry.parameters["dimension_metadata"]["shaft_review"]
        binding = proof["side_views"][0]
        if view.scale * min(proof["diameter_mm"], binding["span_mm"]) < 2 * standard.dimension.arrow_size_mm:
            raise LayoutOverflowError(spec.sheet.scale, "larger-sheet-required")
        if (view.name != binding["view"]
                or not all(i in view.source_indices for i in binding["entity_indices"])):
            raise ValueError("The chosen view lacks the shaft dimension outlines")
        side = binding["placement"]
        shaft_edges = tuple(tuple(p) for p in binding["edge_points_mm"])

    if orientation in {"diameter", "radius"} and isinstance(target_entity, (CircleEntity, ArcEntity, CircularEntity)):
        cx = target_entity.center[0] * view.scale + view.translation[0]
        cy = target_entity.center[1] * view.scale + view.translation[1]
        r_sheet = target_entity.radius * view.scale
        dx_vc = cx - view.bounds.center[0]
        dy_vc = cy - view.bounds.center[1]
        pref_l_side = spec.geometry.parameters.get("preferred_leader_side")
        if hypot(dx_vc, dy_vc) > 2.0:
            # Off-center hole/boss/fillet: point leader tail strictly outward away from view center!
            out_deg = degrees(atan2(dy_vc if abs(dy_vc) >= 1.0 else 0.45 * abs(dx_vc), dx_vc))
            if orientation == "radius":
                base_angles: tuple[float, ...] = (
                    out_deg % 360.0,
                    (out_deg + 35.0) % 360.0,
                    (out_deg - 35.0) % 360.0,
                    (out_deg + 180.0) % 360.0,
                )
            else:
                base_angles = (
                    (out_deg + 180.0) % 360.0,
                    out_deg % 360.0,
                    (out_deg + 145.0) % 360.0,
                    (out_deg + 215.0) % 360.0,
                )
        else:
            lane_key = (view.name, "radial")
            radial_idx = lane_counts.get(lane_key, 0)
            lane_counts[lane_key] = radial_idx + 1
            if pref_l_side == "right":
                angles = (25.0, -35.0, 55.0, -55.0, 145.0, -145.0)
            elif pref_l_side == "left":
                angles = (145.0, -145.0, 115.0, -115.0, 25.0, -35.0)
            else:
                angles = (25.0, 145.0, -35.0, -145.0, 65.0, 115.0)
            rot_angles = angles[radial_idx % len(angles) :] + angles[: radial_idx % len(angles)]
            base_angles = rot_angles

        other_outline_ents = [
            spec.geometry.entities[src_idx]
            for src_idx in view.source_indices
            if src_idx != dimension.target_entity_index
            and 0 <= src_idx < len(spec.geometry.entities)
            and spec.geometry.entities[src_idx].layer == "OUTLINE"
        ]
        other_views = tuple(ov.bounds for ov in views_by_name.values() if ov.name != view.name)
        body_text_h = standard.text_styles["normal"].height_mm if "normal" in standard.text_styles else standard.dimension.text_height_mm
        label_top_h = 5.0 + body_text_h + 3.0
        view_label_boxes = tuple(
            Bounds(
                ov.bounds.center[0] - 24.0,
                ov.bounds.max_y,
                ov.bounds.center[0] + 24.0,
                ov.bounds.max_y + label_top_h,
            )
            for ov in views_by_name.values()
        )
        text_h = standard.dimension.text_height_mm
        angle_deg = base_angles[0]
        extra_dist = 0.0

        def _radial_cand_clean(ang_c: float, ext_c: float) -> bool:
            tb_c = _estimate_radial_mtext_box(cx, cy, r_sheet, ang_c, ext_c, label, text_h, orientation)
            full_b = (
                Bounds(
                    min(cx - r_sheet, tb_c.min_x),
                    min(cy - r_sheet, tb_c.min_y),
                    max(cx + r_sheet, tb_c.max_x),
                    max(cy + r_sheet, tb_c.max_y),
                )
                if ext_c > 1e-6
                else tb_c
            )
            if printable is not None and not printable.contains(full_b):
                return False
            if any(full_b.intersects(pz) for pz in protected):
                return False
            if any(full_b.intersects(ov_b) for ov_b in other_views):
                return False
            if any(tb_c.intersects(vl_b) for vl_b in view_label_boxes):
                return False
            if ext_c > 1e-6:
                rad_c = radians(ang_c)
                tip_pt = (cx + (r_sheet + ext_c) * cos(rad_c), cy + (r_sheet + ext_c) * sin(rad_c))
                if any(_segment_intersects_bounds((cx, cy), tip_pt, vl_b, pad=0.5) for vl_b in view_label_boxes):
                    return False
                if any(_segment_intersects_bounds((cx, cy), tip_pt, ov_b, pad=0.5) for ov_b in other_views):
                    return False
            return not any(_spec_outline_entity_hits_box(oe, view, tb_c) for oe in other_outline_ents)

        found_clean = False
        for cand_ang in base_angles:
            if _radial_cand_clean(cand_ang, 0.0):
                angle_deg = cand_ang
                extra_dist = 0.0
                found_clean = True
                break

        if not found_clean and other_outline_ents:
            # Step callout outside the enclosing view contour along each candidate ray direction
            if pref_l_side == "left" or dx_vc < -2.0:
                step_angles: tuple[float, ...] = (
                    -125.0,
                    -112.0,
                    -100.0,
                    -95.0,
                    125.0,
                    112.0,
                    100.0,
                    95.0,
                    -88.0,
                    88.0,
                    -140.0,
                    140.0,
                    *base_angles,
                    -60.0,
                    -45.0,
                    45.0,
                    60.0,
                    -35.0,
                    35.0,
                )
            elif pref_l_side == "right" or dx_vc > 2.0:
                step_angles = (
                    -45.0,
                    45.0,
                    -60.0,
                    60.0,
                    -35.0,
                    35.0,
                    -75.0,
                    75.0,
                    -84.0,
                    84.0,
                    *base_angles,
                    -125.0,
                    125.0,
                    -105.0,
                    105.0,
                )
            else:
                step_angles = (
                    *base_angles,
                    -45.0,
                    -135.0,
                    -60.0,
                    -120.0,
                    35.0,
                    145.0,
                    -35.0,
                    -145.0,
                    55.0,
                    125.0,
                    -102.0,
                    102.0,
                    -78.0,
                    78.0,
                    20.0,
                    160.0,
                )

            def _ray_exit_dist(ang_deg_val: float) -> float:
                ux = cos(radians(ang_deg_val))
                uy = sin(radians(ang_deg_val))
                tx = ((view.bounds.max_x - cx) / ux) if ux > 1e-6 else (((view.bounds.min_x - cx) / ux) if ux < -1e-6 else 1e9)
                ty = ((view.bounds.max_y - cy) / uy) if uy > 1e-6 else (((view.bounds.min_y - cy) / uy) if uy < -1e-6 else 1e9)
                return max(4.0, min(tx, ty))

            for extra_pad in (8.5, 16.5):
                for cand_ang in step_angles:
                    ang_mod = cand_ang % 360.0
                    ext_c = max(8.0, _ray_exit_dist(ang_mod) - r_sheet + extra_pad)
                    if _radial_cand_clean(ang_mod, ext_c):
                        angle_deg = ang_mod
                        extra_dist = round(ext_c, 3)
                        found_clean = True
                        break
                if found_clean:
                    break

        if extra_dist > 1e-6:
            tb_est = _estimate_radial_mtext_box(cx, cy, r_sheet, angle_deg, extra_dist, label, text_h, orientation)
            est_bounds = Bounds(
                min(cx - r_sheet, tb_est.min_x),
                min(cy - r_sheet, tb_est.min_y),
                max(cx + r_sheet, tb_est.max_x),
                max(cy + r_sheet, tb_est.max_y),
            )
        else:
            pad = max(r_sheet, standard.dimension.text_height_mm * 2.0)
            est_bounds = Bounds(cx - pad, cy - pad, cx + pad, cy + pad)
        return AnnotationLayout(
            "dimension",
            label,
            est_bounds,
            "DIM",
            points=((cx, cy), (angle_deg, extra_dist)),
            radius=r_sheet,
            annotation_id=f"dimension-{index}",
            group_id=f"dimension-{index}",
            owner_view=view.name,
            allowed_contact=("own-view-endpoint", "own-view-feature"),
            dim_kind=orientation,
        )

    if orientation == "aligned" and isinstance(target_entity, LineEntity):
        p1 = (
            target_entity.start[0] * view.scale + view.translation[0],
            target_entity.start[1] * view.scale + view.translation[1],
        )
        p2 = (
            target_entity.end[0] * view.scale + view.translation[0],
            target_entity.end[1] * view.scale + view.translation[1],
        )
        lane_key = (view.name, "aligned")
        lane = lane_counts.get(lane_key, 0) + 1
        lane_counts[lane_key] = lane
        dist = -(standard.dimension.gap_mm + (lane - 1) * band)
        min_x, max_x = min(p1[0], p2[0]) - abs(dist), max(p1[0], p2[0]) + abs(dist)
        min_y, max_y = min(p1[1], p2[1]) - abs(dist), max(p1[1], p2[1]) + abs(dist)
        return AnnotationLayout(
            "dimension",
            label,
            Bounds(min_x, min_y, max_x, max_y),
            "DIM",
            points=(p1, p2),
            radius=dist,
            annotation_id=f"dimension-{index}",
            group_id=f"dimension-{index}",
            owner_view=view.name,
            allowed_contact=("own-view-endpoint", "own-view-feature"),
            dim_kind="true_aligned",
        )

    if shaft_edges:
        x0, x1 = (shaft_edges[i][0] * view.scale + view.translation[0] for i in (0, 2))
        y0, y1 = (shaft_edges[i][1] * view.scale + view.translation[1] for i in (0, 2))
    elif target_entity is not None:
        eb = _entity_exact_bounds(target_entity)
        x0 = eb.min_x * view.scale + view.translation[0]
        x1 = eb.max_x * view.scale + view.translation[0]
        y0 = eb.min_y * view.scale + view.translation[1]
        y1 = eb.max_y * view.scale + view.translation[1]
    else:
        span = dimension.value * view.scale
        cx, cy = view.bounds.center
        x0, x1 = cx - span / 2.0, cx + span / 2.0
        y0, y1 = cy - span / 2.0, cy + span / 2.0

    if orientation == "vertical":
        lane_key = (view.name, side or "right")
        lane = lane_counts.get(lane_key, 0) + 1
        lane_counts[lane_key] = lane
        x_start = view.bounds.max_x + band * (lane - 1)
        x_line = x_start + standard.dimension.gap_mm
        if side == "left":
            x_start = view.bounds.min_x - band * lane
            x_line = x_start + band - standard.dimension.gap_mm
        by0, by1 = (min(y0, y1), max(y0, y1)) if abs(y1 - y0) > 1e-6 else (y0 - 0.5, y0 + 0.5)
        x_edge_ref = x1 if target_entity is not None else view.bounds.max_x
        if side == "left":
            x_edge_ref = view.bounds.min_x
        opp_x_ref = x0 if target_entity is not None else None
        return AnnotationLayout(
            "dimension",
            label,
            Bounds(x_start, by0, x_start + band, by1),
            "DIM",
            points=((x_edge_ref, y0), (x_line, y1)),
            radius=opp_x_ref,
            annotation_id=f"dimension-{index}",
            group_id=f"dimension-{index}",
            owner_view=view.name,
            allowed_contact=("own-view-endpoint",),
            dim_kind="vertical",
            projection_extrema=shaft_edges or _projection_extrema(spec, view, dimension),
            shaft_diameter=shaft,
            shaft_station=binding["inside_at_mm"] if shaft else None,
        )

    lane_key = (view.name, side or "bottom")
    lane = lane_counts.get(lane_key, 0) + 1
    lane_counts[lane_key] = lane
    y = view.bounds.min_y - band * lane
    if side == "top":
        y = view.bounds.max_y + band * (lane - 1)
    bx0, bx1 = (min(x0, x1), max(x0, x1)) if abs(x1 - x0) > 1e-6 else (x0 - 0.5, x0 + 0.5)
    min_inside_span = 2.2 * standard.dimension.arrow_size_mm + len(label) * standard.dimension.text_height_mm * 0.75 + 3.0
    if (bx1 - bx0) < min_inside_span:
        extra_right = standard.dimension.arrow_size_mm * 1.8 + max(6.0, len(label) * standard.dimension.text_height_mm * 0.85)
        bx1 = min(view.bounds.max_x + extra_right, bx1 + extra_right)
    y_edge_ref = y0 if target_entity is not None else view.bounds.min_y
    if side == "top":
        y_edge_ref = view.bounds.max_y
    opp_y_ref = y1 if target_entity is not None else None
    return AnnotationLayout(
        "dimension",
        label,
        Bounds(bx0, y, bx1, y + band),
        "DIM",
        points=((x0, y_edge_ref), (x1, y + standard.dimension.gap_mm)),
        radius=opp_y_ref,
        annotation_id=f"dimension-{index}",
        group_id=f"dimension-{index}",
        owner_view=view.name,
        allowed_contact=("own-view-endpoint",),
        dim_kind="aligned",
        projection_extrema=shaft_edges or _projection_extrema(spec, view, dimension),
        shaft_diameter=shaft,
        shaft_station=binding["inside_at_mm"] if shaft else None,
    )


def _text(kind: str, text: str, x: float, y: float, height: float, *, width_factor: float = 1.0, annotation_id: str = "", group_id: str = "", owner_view: str | None = None, owner_zone: str | None = None, allowed_contact: tuple[str, ...] = ()) -> AnnotationLayout:
    identifier = annotation_id or kind
    width_mm = max(height, measure_text_width_mm(text, height, width_factor=width_factor))
    return AnnotationLayout(kind, text, Bounds(x, y, x + width_mm, y + height), "TEXT", points=((x, y),), annotation_id=identifier, group_id=group_id or identifier, owner_view=owner_view, owner_zone=owner_zone, allowed_contact=allowed_contact)
def _parse_scale(value: str) -> Decimal:
    try:
        left, right = value.split(":", 1)
        numerator, denominator = Decimal(left), Decimal(right)
    except (AttributeError, InvalidOperation, ValueError) as error:
        raise _ScaleRepresentationError(f"invalid drawing scale: {value}") from error
    if not numerator.is_finite() or not denominator.is_finite() or numerator <= 0 or denominator <= 0:
        raise _ScaleRepresentationError(f"invalid drawing scale: {value}")
    return numerator / denominator


def _fitting_scale_candidates(requested: Decimal) -> Iterable[tuple[Decimal, str]]:
    for candidate, label in ((Decimal(10), "10:1"), (Decimal(5), "5:1"), (Decimal(2), "2:1"), (Decimal(1), "1:1")):
        if candidate < requested:
            yield candidate, label
    exponent = 0
    while True:
        for multiplier in (2, 5, 10):
            value = Decimal(multiplier).scaleb(exponent)
            candidate = Decimal(1) / value
            if candidate < requested:
                yield candidate, f"1:{_compact_decimal(value)}"
        exponent += 1


def next_smaller_standard_scale(current_scale: str, suggested: str | None = None) -> str | None:
    """Return the next smaller GB/T standard engineering scale (`1:1 -> 1:2 -> 1:5 -> 1:10 ...`)."""
    try:
        cur_dec = _parse_scale(current_scale)
    except _ScaleRepresentationError:
        return None
    if suggested and ":" in suggested:
        try:
            sug_dec = _parse_scale(suggested)
            if Decimal(0) < sug_dec < cur_dec:
                _representable_scale(sug_dec)
                return suggested
        except _ScaleRepresentationError:
            pass
    for cand_dec, label in _fitting_scale_candidates(cur_dec):
        try:
            _representable_scale(cand_dec)
            return label
        except _ScaleRepresentationError:
            return None
    return None


def _compact_decimal(value: Decimal) -> str:
    integral = value.to_integral_exact()
    if integral.adjusted() < 20:
        return format(integral, "f")
    coefficient = integral.scaleb(-integral.adjusted()).normalize()
    return f"{format(coefficient, 'f')}e{integral.adjusted()}"
