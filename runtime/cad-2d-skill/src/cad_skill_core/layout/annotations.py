"""Atomic rendered-entity layout finalization for ezdxf documents."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import replace
from io import StringIO
from math import ceil, cos, hypot, isclose, isfinite, radians, sin
from sys import float_info

import ezdxf
from ezdxf import bbox
from ezdxf.enums import TextEntityAlignment
from ezdxf.lldxf.tagger import ascii_tags_loader, tag_compiler
from ezdxf.math import Matrix44, arc_angle_span_deg

from cad_skill_core.fonts.models import ResolvedFont
from cad_skill_core.fonts.style_map import (
    dxf_style_matches_font_pair,
    normalize_shx_font_pair,
    resolved_font_style_pair,
)
from cad_skill_core.geometry.dxf_writer import mark_titleblock_item
from cad_skill_core.schema.models import DrawingSpec
from cad_skill_core.standards.profile import DrawingStandard

from .constraint_solver import pack_linear_dimension_lanes, solve_global_annotation_layout
from .models import AnnotationLayout, Bounds, GeometryBounds, LayoutOverflowError, LayoutPlan
from .plan import _arc_span_bounds


_LINETYPE_PATTERNS = {
    "CENTER": [2.0, 1.25, -0.25, 0.25, -0.25],
    "HIDDEN": [1.0, 0.5, -0.5],
}
_FRAME_TEXT_CLEARANCE_MM = 2.0


class _CollisionError(ValueError):
    def __init__(self, message: str, *, contour_dimension: int | None = None) -> None:
        super().__init__(message)
        self.contour_dimension = contour_dimension


def apply_annotations(
    doc: ezdxf.document.Drawing,
    plan: LayoutPlan,
    spec: DrawingSpec,
    standard: DrawingStandard | None = None,
    fonts: Mapping[str, ResolvedFont] | None = None,
) -> LayoutPlan:
    """Solve, measure, validate, and atomically apply a layout.

    The caller document is never used as a staging area. Existing resources
    are checked read-only, then a scratch clone receives additions, source
    transforms, candidate annotations, rendering, and collision checks.
    """

    del standard  # the plan is the immutable standard-derived resource contract
    scratch_base = deepcopy(doc)
    _validate_plan_scales(plan, spec.sheet.scale)
    _validate_existing_resources(scratch_base, plan, fonts)
    _install_missing_resources(scratch_base, plan, fonts)
    _transform_source_entities(scratch_base, plan, spec)
    plan = _center_measured_source_geometry(scratch_base, plan)
    pre_pack_anns = plan.annotations
    plan = pack_linear_dimension_lanes(plan)
    plan = _preserve_explicit_outer_dimension_tracks(plan, pre_pack_anns)
    gear = _generated_gear(spec)

    solved: tuple[ezdxf.document.Drawing, LayoutPlan, tuple[tuple[int, int], ...]] | None = None
    last_collision: _CollisionError | None = None
    bounds_cache: dict[tuple[object, ...], Bounds] = {}
    for candidate in _candidate_plans(plan):
        scratch = deepcopy(scratch_base)
        finalized, spans = _emit_measure(
            scratch,
            candidate,
            bounds_cache=bounds_cache,
            measure_views=False,
            gear=gear,
        )
        try:
            _validate_final_layout(finalized, doc=scratch, spans=spans, spec=spec)
        except _CollisionError as error:
            last_collision = error
            continue
        solved = scratch, finalized, spans
        break

    if solved is None:
        last_emitted_pair: list[tuple[ezdxf.document.Drawing | None, tuple[tuple[int, int], ...] | None]] = [(None, None)]

        def _tracked_emit_measure(
            s_doc: ezdxf.document.Drawing, c_plan: LayoutPlan
        ) -> tuple[LayoutPlan, tuple[tuple[int, int], ...]]:
            fin, sp = _emit_measure(
                s_doc,
                c_plan,
                bounds_cache=bounds_cache,
                measure_views=False,
                gear=gear,
            )
            last_emitted_pair[0] = (s_doc, sp)
            return fin, sp

        def _tracked_validate(fin_plan: LayoutPlan) -> None:
            s_doc, sp = last_emitted_pair[0]
            _validate_final_layout(fin_plan, doc=s_doc, spans=sp, spec=spec)

        solved = solve_global_annotation_layout(
            scratch_base,
            plan,
            emit_measure_fn=_tracked_emit_measure,
            validate_fn=_tracked_validate,
            allowed_pair_fn=allowed_annotation_pair,
        )
        if solved is None:
            stepped_radial = _step_out_radial_dimensions_plan(plan)
            if stepped_radial is not None:
                solved = solve_global_annotation_layout(
                    scratch_base,
                    stepped_radial,
                    emit_measure_fn=_tracked_emit_measure,
                    validate_fn=_tracked_validate,
                    allowed_pair_fn=allowed_annotation_pair,
                )
        # A short dimension can render its text above the line, inside the
        # outline. The solver permits contact with the owning view, so this
        # collision alone may never prompt it to try the next outside track.
        if solved is None and last_collision is not None and last_collision.contour_dimension is not None:
            index = last_collision.contour_dimension
            ann = plan.annotations[index]
            if (ann.dim_kind == "aligned" and ann.projection_extrema
                    and spec.geometry.parameters.get("projected_from_3d_file")):
                origin, (x, y) = ann.points
                band = plan.dimension_gap_mm + plan.dimension_text_height_mm + plan.dimension_arrow_size_mm
                next_y = y - band if y < origin[1] else y + band
                shifted = replace(ann, points=(origin, (x, next_y)))
                retry = replace(plan, annotations=plan.annotations[:index] + (shifted,) + plan.annotations[index + 1 :])
                scratch = deepcopy(scratch_base)
                finalized, spans = _tracked_emit_measure(scratch, retry)
                try:
                    _tracked_validate(finalized)
                except _CollisionError as error:
                    last_collision = error
                else:
                    solved = scratch, finalized, spans

        if solved is None and spec.geometry.parameters.get("projected_from_3d_file"):
            # On very small drawings a short vertical dimension puts its text
            # above the view. Stepping further right cannot clear a caption
            # inside the extension-line bounds. Try lifting only that caption.
            measured, _ = _tracked_emit_measure(deepcopy(scratch_base), plan)
            captions = list(plan.annotations)
            for i, label in enumerate(measured.annotations):
                if label.kind != "view-label":
                    continue
                tops = [d.bounds.max_y for d in measured.annotations
                        if d.kind == "dimension" and d.projection_extrema and d.dim_kind == "vertical"
                        and d.owner_view == label.owner_view and label.bounds.intersects(d.bounds)]
                if tops:
                    original = plan.annotations[i]
                    x, y = original.points[0]
                    lift = max(tops) - label.bounds.min_y + plan.dimension_text_height_mm / 2
                    captions[i] = replace(original, points=((x, y + lift),))
            if tuple(captions) != plan.annotations:
                scratch = deepcopy(scratch_base)
                finalized, spans = _tracked_emit_measure(scratch, replace(plan, annotations=tuple(captions)))
                try:
                    _tracked_validate(finalized)
                except _CollisionError as error:
                    last_collision = error
                else:
                    solved = scratch, finalized, spans

    if solved is None:
        raise LayoutOverflowError(spec.sheet.scale, "larger-sheet-required") from last_collision

    scratch, finalized, spans = solved
    _set_sheet_measurement_factors(scratch, finalized, spans, spec)
    # Model coordinates are already transformed to sheet millimetres. Preserve
    # the solved page, including its margins, independently of DXF defaults.
    sheet = finalized.sheet_bounds
    scratch.ezdxf_metadata()["CAD_SKILL_MODEL_SHEET_MM_V1"] = f"{sheet.width:g}x{sheet.height:g}"
    success_text = _serialized(scratch)
    ezdxf.read(StringIO(success_text))
    backup = deepcopy(doc)
    try:
        _reload_document(doc, success_text)
        finalized = _measure_document(doc, finalized, spans, capture_handles=True)
        _validate_final_layout(finalized, doc=doc, spans=spans, spec=spec)
    except Exception:
        _reload_document(doc, _serialized(backup))
        raise
    return finalized


def _generated_gear(spec: DrawingSpec) -> bool:
    params = spec.geometry.parameters
    return (not params.get("projected_from_3d_file")
            and params.get("part_family") in ("spur-gear", "gear-section")
            and params.get("section_axis") in ("horizontal", "vertical"))


def _gear_dimension_formats(doc, dimensions, spec: DrawingSpec) -> dict[str, str]:
    """Only generated gear dimensions may opt in to source-bound fit suffixes."""
    from .plan import format_spec_dimension_label

    suffixes = {}
    precision = 0
    for source in spec.dimensions:
        if not source.param_key or source.suffix:
            continue
        # Only use a tolerance from this gear parameter, never parse free text.
        nominal = spec.geometry.parameters.get(source.param_key + "_mm")
        if nominal != source.value:
            continue
        precision = max(precision, len(f"{nominal:g}".partition(".")[2]))
        if source.tolerance_upper is None and source.tolerance_lower is None:
            continue
        full = format_spec_dimension_label(source, spec)
        plain = format_spec_dimension_label(source.model_copy(update={
            "tolerance_upper": None, "tolerance_lower": None,
        }), spec)
        if full.startswith(plain) and len(full) > len(plain):
            suffixes[full] = full[len(plain):]

    # Keep the exact decimal point and precision through a DWG round trip.
    # Never change a style that is also used by a pre-existing dimension.
    generated = {entity.dxf.handle for entity, _ in dimensions}
    if precision <= 8 and "DIM" in doc.dimstyles and all(
        entity.dxf.handle in generated for entity in doc.query('DIMENSION[dimstyle=="DIM"]')
    ):
        style = doc.dimstyles.get("DIM")
        style.dxf.dimdsep = ord(".")
        style.dxf.dimdec = max(style.dxf.dimdec, precision)
        # ezdxf treats a reloaded DIMRND=0 as rounding to integer on
        # regeneration. Match the displayed decimal place instead.
        if not style.dxf.dimrnd and 0 < style.dxf.dimdec <= 8:
            style.dxf.dimrnd = 10.0 ** -style.dxf.dimdec
    return suffixes


def _set_sheet_measurement_factors(doc, plan: LayoutPlan, spans, spec: DrawingSpec) -> None:
    """Retain engineering lengths when model-space geometry was placed in paper millimetres."""
    from cad_skill_core.dimension_labels import cache_generated_distance, use_measured_text
    scales = {view.name: view.scale for view in plan.views}
    shared = set(scales.values())
    dimensions = []
    shaft_handles = set()
    space = doc.modelspace()
    for annotation, (start, end) in zip(plan.annotations, spans, strict=True):
        if annotation.kind != "dimension":
            continue
        scale = scales.get(annotation.owner_view)
        if scale is None and len(shared) == 1:
            scale = next(iter(shared))
        if scale is None:
            raise ValueError("Cannot assign a sheet scale to a dimension without its owner view")
        for index in range(start, end):
            entity = space[index]
            if entity.dxftype() == "DIMENSION" and entity.dimtype in (0, 1, 3, 4):
                dimensions.append((entity, 1.0 / scale))
                if annotation.shaft_diameter:
                    shaft_handles.add(entity.dxf.handle)
    if not dimensions:
        return
    factors = {factor for _, factor in dimensions}
    external = bool(spec.geometry.parameters.get("projected_from_3d_file"))
    suffixes = _gear_dimension_formats(doc, dimensions, spec) if _generated_gear(spec) else None

    def set_measured_text(entity):
        if suffixes is None:
            return use_measured_text(entity)
        suffix = suffixes.get(entity.dxf.get("text", ""), "")
        return use_measured_text(entity, tolerance_suffix=suffix, allow_display_rounding=True)

    if factors == {1.0} and not external:
        for dimension, _ in dimensions:
            set_measured_text(dimension)
            cache_generated_distance(dimension)
        return
    generated = {entity.dxf.handle for entity, _ in dimensions}
    # Use DIMSTYLE where possible so DWG round trips retain the scale even in
    # readers without per-entity override support. Leave existing dimensions alone.
    use_style = len(factors) == 1 and all(
        entity.dxf.handle in generated for entity in doc.query('DIMENSION[dimstyle=="DIM"]')
    )
    if use_style:
        style = doc.dimstyles.get("DIM")
        style.dxf.dimlfac = next(iter(factors))
        if external:
            style.dxf.dimdsep = ord(".")
    for entity, factor in dimensions:
        if not use_style:
            override = entity.override()
            override["dimlfac"] = factor
            override.commit()
        # Preserve special labels (quantity, diameter, fit and tolerance).
        # A plain projected linear measurement can track definition-point edits.
        if external and use_style and entity.dimtype in (0, 1):
            nominal = float(entity.get_measurement()) * factor
            if entity.dxf.text == f"{nominal:.2f}".rstrip("0").rstrip("."):
                entity.dxf.text = "<>"
            elif entity.dxf.handle in shaft_handles:
                if entity.dxf.text != "⌀" + f"{nominal:.2f}".rstrip("0").rstrip("."):
                    raise ValueError("Projected shaft diameter does not match printed value")
                entity.dxf.text = "⌀<>"
        else:
            set_measured_text(entity)
        cache_generated_distance(entity)


def _emit_measure(
    doc: ezdxf.document.Drawing,
    plan: LayoutPlan,
    *,
    bounds_cache: dict[tuple[object, ...], Bounds] | None = None,
    measure_views: bool = True,
    gear: bool = False,
) -> tuple[LayoutPlan, tuple[tuple[int, int], ...]]:
    modelspace = doc.modelspace()
    spans: list[tuple[int, int]] = []
    for annotation in plan.annotations:
        start = len(modelspace)
        _emit(modelspace, annotation, plan, gear=gear)
        if annotation.owner_zone == "title" and (
            annotation.kind == "table-grid" or annotation.kind in _CENTERED_CELL_KINDS
        ):
            for index in range(start, len(modelspace)):
                mark_titleblock_item(modelspace[index])
        spans.append((start, len(modelspace)))
    span_tuple = tuple(spans)
    measured = _measure_document(
        doc,
        plan,
        span_tuple,
        bounds_cache=bounds_cache,
        measure_views=measure_views,
    )
    centered = _center_measured_view_labels(doc, measured, span_tuple)
    return centered, span_tuple


_CENTERED_CELL_KINDS = {
    "title-label",
    "title-material",
    "title",
    "drawing-number",
    "scale",
    "projection",
    "parts-column",
    "parts-row",
}


def _center_measured_view_labels(
    doc: ezdxf.document.Drawing,
    plan: LayoutPlan,
    spans: tuple[tuple[int, int], ...],
) -> LayoutPlan:
    """Center view labels and table cell text from their real rendered bounds."""

    entities = list(doc.modelspace())
    views = {view.name: view.bounds for view in plan.views}
    updated: list[AnnotationLayout] = []
    for annotation, (start, end) in zip(plan.annotations, spans, strict=True):
        if annotation.kind in _CENTERED_CELL_KINDS and len(annotation.points) >= 2:
            target_cx, target_cy = annotation.points[1]
            dx = target_cx - annotation.bounds.center[0]
            dy = target_cy - annotation.bounds.center[1]
            if not (isclose(dx, 0.0, abs_tol=1e-12) and isclose(dy, 0.0, abs_tol=1e-12)):
                matrix = Matrix44.translate(dx, dy, 0.0)
                for entity in entities[start:end]:
                    entity.transform(matrix)
                updated.append(
                    replace(
                        annotation,
                        bounds=Bounds(
                            annotation.bounds.min_x + dx,
                            annotation.bounds.min_y + dy,
                            annotation.bounds.max_x + dx,
                            annotation.bounds.max_y + dy,
                        ),
                        points=((annotation.points[0][0] + dx, annotation.points[0][1] + dy), (target_cx, target_cy)),
                    )
                )
            else:
                updated.append(annotation)
            continue
        if annotation.kind != "view-label" or annotation.owner_view is None:
            updated.append(annotation)
            continue
        desired_dx = views[annotation.owner_view].center[0] - annotation.bounds.center[0]
        lower = (
            plan.printable_bounds.min_x
            + _FRAME_TEXT_CLEARANCE_MM
            - annotation.bounds.min_x
        )
        upper = (
            plan.printable_bounds.max_x
            - _FRAME_TEXT_CLEARANCE_MM
            - annotation.bounds.max_x
        )
        if lower > upper:
            lower = plan.printable_bounds.min_x - annotation.bounds.min_x
            upper = plan.printable_bounds.max_x - annotation.bounds.max_x
        dx = _clamp(desired_dx, lower, upper)
        if isclose(dx, 0.0, abs_tol=1e-12):
            updated.append(annotation)
            continue
        matrix = Matrix44.translate(dx, 0.0, 0.0)
        for entity in entities[start:end]:
            entity.transform(matrix)
        updated.append(
            replace(
                annotation,
                bounds=Bounds(
                    annotation.bounds.min_x + dx,
                    annotation.bounds.min_y,
                    annotation.bounds.max_x + dx,
                    annotation.bounds.max_y,
                ),
                points=tuple((x + dx, y) for x, y in annotation.points),
            )
        )
    return replace(plan, annotations=tuple(updated))


def _annotation_measure_cache_key(annotation: AnnotationLayout, plan: LayoutPlan) -> tuple[object, ...]:
    return (
        annotation.kind,
        annotation.dim_kind,
        annotation.layer,
        annotation.style,
        annotation.text,
        annotation.points,
        annotation.radius,
        annotation.projection_extrema,
        annotation.shaft_diameter,
        annotation.shaft_station,
        annotation.bounds if annotation.kind == "frame" else None,
        plan.text_height_mm,
        plan.dimension_text_height_mm,
        plan.dimension_arrow_size_mm,
        plan.dimension_gap_mm,
    )


def _measure_document(
    doc: ezdxf.document.Drawing,
    plan: LayoutPlan,
    spans: tuple[tuple[int, int], ...],
    *,
    capture_handles: bool = False,
    bounds_cache: dict[tuple[object, ...], Bounds] | None = None,
    measure_views: bool = True,
) -> LayoutPlan:
    entities = list(doc.modelspace())
    measured_ann_list: list[AnnotationLayout] = []
    for annotation, (start, end) in zip(plan.annotations, spans, strict=True):
        slice_ents = entities[start:end]
        if bounds_cache is not None:
            ckey = _annotation_measure_cache_key(annotation, plan)
            ann_bounds = bounds_cache.get(ckey)
            if ann_bounds is None:
                ann_bounds = _measured_bounds(slice_ents, annotation.bounds)
                bounds_cache[ckey] = ann_bounds
        else:
            ann_bounds = _measured_bounds(slice_ents, annotation.bounds)
        measured_ann_list.append(
            replace(
                annotation,
                bounds=ann_bounds,
                entity_handles=(
                    _entity_handles(slice_ents)
                    if capture_handles
                    else annotation.entity_handles
                ),
            )
        )
    measured_annotations = tuple(measured_ann_list)
    if not measure_views and not capture_handles:
        return replace(plan, annotations=measured_annotations)
    measured_views = []
    for view in plan.views:
        if not view.source_indices:
            measured_views.append(view)
            continue
        src_ents = [entities[index] for index in view.source_indices]
        measured_views.append(
            replace(
                view,
                geometry_bounds=_measured_geometry_bounds(src_ents, view.geometry_bounds),
                source_handles=(
                    _entity_handles(src_ents)
                    if capture_handles
                    else view.source_handles
                ),
            )
        )
    return replace(plan, annotations=measured_annotations, views=tuple(measured_views))


def _entity_handles(entities: list[object]) -> tuple[str, ...]:
    """Capture handles only from the successfully committed real document."""

    return tuple(str(entity.dxf.handle) for entity in entities)


def _planar_arc_extents(arc: ezdxf.entities.Arc) -> tuple[float, float, float, float] | None:
    """Measure a native +Z arc directly, avoiding the bbox of a Bézier approximation."""
    dxf = arc.dxf
    if dxf.thickness != 0 or tuple(dxf.extrusion) != (0, 0, 1):
        return None
    center = dxf.center.x, dxf.center.y
    if not all(isfinite(value) for value in (*center, dxf.radius, dxf.start_angle, dxf.end_angle)):
        return None
    sweep = arc_angle_span_deg(dxf.start_angle, dxf.end_angle)
    if dxf.radius <= 0 or sweep <= 0:
        return None
    bounds = _arc_span_bounds(center, dxf.radius, dxf.start_angle, sweep).as_tuple()
    return bounds if all(isfinite(value) for value in bounds) else None


def _fast_simple_entities_extents(entities: list[object]) -> tuple[float, float, float, float] | None:
    """Fast 2D WCS bbox for lines, circles, planar arcs and straight polylines."""
    if not entities:
        return None
    min_x = float("inf")
    min_y = float("inf")
    max_x = float("-inf")
    max_y = float("-inf")
    has_any = False
    for ent in entities:
        dt = ent.dxftype()  # type: ignore[attr-defined]
        if dt == "LINE":
            s = ent.dxf.start  # type: ignore[attr-defined]
            e = ent.dxf.end  # type: ignore[attr-defined]
            sx, sy = float(s.x), float(s.y)
            ex, ey = float(e.x), float(e.y)
            if sx < min_x:
                min_x = sx
            if ex < min_x:
                min_x = ex
            if sx > max_x:
                max_x = sx
            if ex > max_x:
                max_x = ex
            if sy < min_y:
                min_y = sy
            if ey < min_y:
                min_y = ey
            if sy > max_y:
                max_y = sy
            if ey > max_y:
                max_y = ey
            has_any = True
        elif dt == "CIRCLE":
            ext = ent.dxf.get("extrusion", None)  # type: ignore[attr-defined]
            if ext is not None and (abs(float(ext.x)) > 1e-6 or abs(float(ext.y)) > 1e-6 or abs(float(ext.z) - 1.0) > 1e-6):
                return None
            c = ent.dxf.center  # type: ignore[attr-defined]
            cx, cy = float(c.x), float(c.y)
            r = abs(float(ent.dxf.radius))  # type: ignore[attr-defined]
            if cx - r < min_x:
                min_x = cx - r
            if cx + r > max_x:
                max_x = cx + r
            if cy - r < min_y:
                min_y = cy - r
            if cy + r > max_y:
                max_y = cy + r
            has_any = True
        elif dt == "ARC":
            bounds = _planar_arc_extents(ent)
            if bounds is None:
                return None
            min_x, min_y = min(min_x, bounds[0]), min(min_y, bounds[1])
            max_x, max_y = max(max_x, bounds[2]), max(max_y, bounds[3])
            has_any = True
        elif dt == "LWPOLYLINE":
            if getattr(ent, "has_arc", True):
                return None
            ext = ent.dxf.get("extrusion", None)  # type: ignore[attr-defined]
            if ext is not None and (abs(float(ext.x)) > 1e-6 or abs(float(ext.y)) > 1e-6 or abs(float(ext.z) - 1.0) > 1e-6):
                return None
            pts = ent.get_points("xy")  # type: ignore[attr-defined]
            if not pts:
                continue
            for p in pts:
                px, py = float(p[0]), float(p[1])
                if px < min_x:
                    min_x = px
                if px > max_x:
                    max_x = px
                if py < min_y:
                    min_y = py
                if py > max_y:
                    max_y = py
            has_any = True
        else:
            return None
    if not has_any:
        return None
    return (min_x, min_y, max_x, max_y)


def _measured_bounds(entities: list[object], fallback: Bounds) -> Bounds:
    fast = _fast_simple_entities_extents(entities)
    if fast is not None:
        min_x, min_y, max_x, max_y = fast
    else:
        measured = bbox.extents(entities)
        if not measured.has_data:
            return fallback
        min_x, min_y = float(measured.extmin.x), float(measured.extmin.y)
        max_x, max_y = float(measured.extmax.x), float(measured.extmax.y)
    epsilon = 1e-6
    if max_x <= min_x:
        min_x -= epsilon
        max_x += epsilon
    if max_y <= min_y:
        min_y -= epsilon
        max_y += epsilon
    return Bounds(min_x, min_y, max_x, max_y)


def _measured_geometry_bounds(
    entities: list[object], fallback: GeometryBounds | None
) -> GeometryBounds | None:
    fast = _fast_simple_entities_extents(entities)
    if fast is not None:
        return GeometryBounds(fast[0], fast[1], fast[2], fast[3])
    measured = bbox.extents(entities)
    if not measured.has_data:
        return fallback
    return GeometryBounds(
        float(measured.extmin.x),
        float(measured.extmin.y),
        float(measured.extmax.x),
        float(measured.extmax.y),
    )


def _center_measured_source_geometry(
    doc: ezdxf.document.Drawing, plan: LayoutPlan
) -> LayoutPlan:
    """Center scratch-rendered source bboxes in their reserved view envelopes."""

    entities = list(doc.modelspace())
    views = []
    for view in plan.views:
        if not view.source_indices:
            views.append(view)
            continue
        measured = _measured_geometry_bounds(
            [entities[index] for index in view.source_indices], view.geometry_bounds
        )
        assert measured is not None
        if _contains_geometry(view.bounds, measured):
            views.append(replace(view, geometry_bounds=measured))
            continue
        width = measured.max_x - measured.min_x
        height = measured.max_y - measured.min_y
        if width > view.bounds.width + 1e-8 or height > view.bounds.height + 1e-8:
            raise LayoutOverflowError("measured-source", "smaller-scale-required")
        dx = view.bounds.center[0] - (measured.min_x + measured.max_x) / 2
        dy = view.bounds.center[1] - (measured.min_y + measured.max_y) / 2
        if abs(dx) > 1e-12 or abs(dy) > 1e-12:
            matrix = Matrix44.translate(dx, dy, 0.0)
            for index in view.source_indices:
                entities[index].transform(matrix)
            measured = GeometryBounds(
                measured.min_x + dx,
                measured.min_y + dy,
                measured.max_x + dx,
                measured.max_y + dy,
            )
        views.append(
            replace(
                view,
                translation=(view.translation[0] + dx, view.translation[1] + dy),
                geometry_bounds=measured,
            )
        )
    return replace(plan, views=tuple(views))


def _candidate_plans(plan: LayoutPlan) -> Iterable[LayoutPlan]:
    balloon_groups = sorted(
        {annotation.group_id for annotation in plan.annotations if annotation.group_id.startswith("balloon-")},
        key=lambda value: int(value.rsplit("-", 1)[1]),
    )
    base_plans = (
        [_place_balloon_lane(plan, balloon_groups, lane) for lane in ("top", "right", "bottom", "left")]
        if balloon_groups
        else [plan]
    )
    for base in base_plans:
        yield from _dimension_variant_plans(base)


def _preserve_explicit_outer_dimension_tracks(
    packed: LayoutPlan,
    original_anns: tuple[AnnotationLayout, ...],
) -> LayoutPlan:
    """Keep explicit repair track step-outs if they sit further outside the view than packed lanes."""
    if len(packed.annotations) != len(original_anns):
        return packed
    views_by_name = {v.name: v for v in packed.views}
    merged: list[AnnotationLayout] = []
    for p_ann, o_ann in zip(packed.annotations, original_anns, strict=True):
        if p_ann.kind != "dimension" or not p_ann.owner_view or p_ann.owner_view not in views_by_name:
            merged.append(p_ann)
            continue
        vb = views_by_name[p_ann.owner_view].bounds
        if p_ann.dim_kind == "aligned" and len(p_ann.points) >= 2 and len(o_ann.points) >= 2:
            o_ydim = float(o_ann.points[1][1])
            p_ydim = float(p_ann.points[1][1])
            # Keep explicit top-side step-out or deeper bottom-side step-out
            if (
                (o_ydim > vb.max_y + 1.0 and p_ydim <= vb.min_y)
                or (o_ydim > p_ydim + 1.0 and o_ydim > vb.max_y)
                or (o_ydim < p_ydim - 1.0 and o_ydim < vb.min_y)
            ):
                merged.append(o_ann)
                continue
            if (o_ydim <= vb.center[1]) == (p_ydim <= vb.center[1]) and not isclose(
                float(p_ann.points[0][1]), float(o_ann.points[0][1]), abs_tol=1e-6
            ):
                p_ann = replace(
                    p_ann,
                    points=((p_ann.points[0][0], o_ann.points[0][1]), p_ann.points[1]),
                )
        elif p_ann.dim_kind == "vertical" and len(p_ann.points) >= 2 and len(o_ann.points) >= 2:
            o_xline = float(o_ann.points[1][0])
            p_xline = float(p_ann.points[1][0])
            if (
                (o_xline < vb.min_x - 1.0 and p_xline >= vb.max_x)
                or (o_xline < p_xline - 1.0 and o_xline < vb.min_x)
                or (o_xline > p_xline + 1.0 and o_xline > vb.max_x)
            ):
                merged.append(o_ann)
                continue
            if (o_xline >= vb.center[0]) == (p_xline >= vb.center[0]) and not isclose(
                float(p_ann.points[0][0]), float(o_ann.points[0][0]), abs_tol=1e-6
            ):
                p_ann = replace(
                    p_ann,
                    points=((o_ann.points[0][0], p_ann.points[0][1]), p_ann.points[1]),
                )
        merged.append(p_ann)
    return replace(packed, annotations=tuple(merged))


def _step_out_radial_dimensions_plan(plan: LayoutPlan) -> LayoutPlan | None:
    """Return a plan where radial dimensions step outside their owner view envelope."""
    views_by_name = {v.name: v for v in plan.views}
    changed = False
    updated: list[AnnotationLayout] = []
    for a in plan.annotations:
        if (
            a.kind == "dimension"
            and a.dim_kind in {"diameter", "radius"}
            and len(a.points) >= 2
            and a.owner_view in views_by_name
        ):
            vb = views_by_name[a.owner_view].bounds
            cx, cy = float(a.points[0][0]), float(a.points[0][1])
            r_s = float(a.radius or 8.0)
            cur_ext = float(a.points[1][1]) if len(a.points[1]) > 1 else 0.0
            half_span = 0.5 * max(vb.width, vb.height)
            need_ext = max(10.0, half_span - r_s + 10.5)
            if cur_ext + 1e-3 < need_ext:
                updated.append(replace(a, points=(a.points[0], (float(a.points[1][0]), round(need_ext, 3)))))
                changed = True
                continue
        updated.append(a)
    return replace(plan, annotations=tuple(updated)) if changed else None


def _dimension_variant_plans(plan: LayoutPlan) -> Iterable[LayoutPlan]:
    yield plan
    has_flexible = any(
        a.kind == "dimension" and a.dim_kind in {"diameter", "radius", "true_aligned"}
        for a in plan.annotations
    )
    if not has_flexible:
        return
    # A stepped callout near a corner may run out of printable width or meet
    # hidden edges. Try the same short reach on the other side before rotating
    # it towards the interior or stepping out by half the full view span.
    mirrored = tuple(
        replace(a, points=(a.points[0], ((180.0 - a.points[1][0]) % 360.0, a.points[1][1])))
        if a.kind == "dimension" and a.dim_kind in {"diameter", "radius"}
        and len(a.points) >= 2 and a.points[1][1] > 1e-6
        else a
        for a in plan.annotations
    )
    if mirrored != plan.annotations:
        yield replace(plan, annotations=mirrored)
    for angle_delta, aligned_mult in ((90.0, -1.0), (180.0, 1.5), (270.0, -1.8), (55.0, 2.2)):
        updated: list[AnnotationLayout] = []
        for a in plan.annotations:
            if a.kind == "dimension" and a.dim_kind in {"diameter", "radius"} and len(a.points) >= 2:
                new_ang = (a.points[1][0] + angle_delta) % 360.0
                updated.append(replace(a, points=(a.points[0], (new_ang, a.points[1][1]))))
            elif a.kind == "dimension" and a.dim_kind == "true_aligned" and a.radius is not None:
                updated.append(replace(a, radius=a.radius * aligned_mult))
            else:
                updated.append(a)
        yield replace(plan, annotations=tuple(updated))
    stepped = _step_out_radial_dimensions_plan(plan)
    if stepped is not None:
        for angle_delta in (0.0, 90.0, 180.0, 270.0, 40.0, -40.0):
            updated_s: list[AnnotationLayout] = []
            for a in stepped.annotations:
                if a.kind == "dimension" and a.dim_kind in {"diameter", "radius"} and len(a.points) >= 2:
                    new_ang = (a.points[1][0] + angle_delta) % 360.0
                    updated_s.append(replace(a, points=(a.points[0], (new_ang, a.points[1][1]))))
                else:
                    updated_s.append(a)
            yield replace(stepped, annotations=tuple(updated_s))


def _place_balloon_lane(
    plan: LayoutPlan, groups: list[str], lane: str
) -> LayoutPlan:
    owner = next(
        annotation.owner_view
        for annotation in plan.annotations
        if annotation.group_id == groups[0]
    )
    view = next(view for view in plan.views if view.name == owner)
    radius = 3.5
    pitch = 10.0
    if lane in {"top", "bottom"}:
        start = view.bounds.center[0] - pitch * (len(groups) - 1) / 2
        y = view.bounds.max_y + 12.0 + radius if lane == "top" else view.bounds.min_y - 12.0 - radius
        centers = {group: (start + index * pitch, y) for index, group in enumerate(groups)}
    else:
        start = view.bounds.center[1] - pitch * (len(groups) - 1) / 2
        x = view.bounds.max_x + 12.0 + radius if lane == "right" else view.bounds.min_x - 12.0 - radius
        centers = {group: (x, start + index * pitch) for index, group in enumerate(groups)}

    updated: list[AnnotationLayout] = []
    for annotation in plan.annotations:
        center = centers.get(annotation.group_id)
        if center is None:
            updated.append(annotation)
            continue
        if lane == "top":
            start_point = (center[0], center[1] - radius)
            end_point = (_clamp(center[0], view.bounds.min_x, view.bounds.max_x), view.bounds.max_y)
        elif lane == "bottom":
            start_point = (center[0], center[1] + radius)
            end_point = (_clamp(center[0], view.bounds.min_x, view.bounds.max_x), view.bounds.min_y)
        elif lane == "right":
            start_point = (center[0] - radius, center[1])
            end_point = (view.bounds.max_x, _clamp(center[1], view.bounds.min_y, view.bounds.max_y))
        else:
            start_point = (center[0] + radius, center[1])
            end_point = (view.bounds.min_x, _clamp(center[1], view.bounds.min_y, view.bounds.max_y))
        if annotation.kind == "balloon":
            updated.append(replace(annotation, bounds=Bounds(center[0] - radius, center[1] - radius, center[0] + radius, center[1] + radius), points=(center,), radius=radius))
        elif annotation.kind == "balloon-text":
            width, height = annotation.bounds.width, annotation.bounds.height
            point = (center[0] - width / 2, center[1] - height / 2)
            updated.append(replace(annotation, bounds=Bounds(point[0], point[1], point[0] + width, point[1] + height), points=(point,)))
        elif annotation.kind == "leader":
            updated.append(replace(annotation, bounds=_line_bounds(start_point, end_point), points=(start_point, end_point)))
        else:
            updated.append(annotation)
    return replace(plan, annotations=tuple(updated))


def _line_bounds(start: tuple[float, float], end: tuple[float, float]) -> Bounds:
    epsilon = 1e-6
    min_x, max_x = sorted((start[0], end[0]))
    min_y, max_y = sorted((start[1], end[1]))
    if min_x == max_x:
        min_x -= epsilon
        max_x += epsilon
    if min_y == max_y:
        min_y -= epsilon
        max_y += epsilon
    return Bounds(min_x, min_y, max_x, max_y)


def _segment_hits_box(
    p0: tuple[float, float],
    p1: tuple[float, float],
    box: Bounds,
    pad: float = 0.0,
) -> bool:
    min_x, min_y = box.min_x - pad, box.min_y - pad
    max_x, max_y = box.max_x + pad, box.max_y + pad
    if min_x >= max_x or min_y >= max_y:
        return False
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


def _dxf_curve_hits_box(ent: object, box: Bounds, pad: float = 0.12) -> bool:
    """Test the actual curve or segments, not the entity's overall bounding box."""
    dt = ent.dxftype()
    if dt == "CIRCLE":
        try:
            wc = ent.ocs().to_wcs(ent.dxf.center)
            cx, cy = float(wc.x), float(wc.y)
            r = float(ent.dxf.radius)
        except Exception:
            return False
        nx = min(max(cx, box.min_x), box.max_x)
        ny = min(max(cy, box.min_y), box.max_y)
        d_min = hypot(cx - nx, cy - ny)
        d_max = max(
            hypot(cx - bx, cy - by)
            for bx in (box.min_x, box.max_x)
            for by in (box.min_y, box.max_y)
        )
        return d_min <= r + pad and d_max >= r - pad
    if dt == "ARC":
        try:
            ocs = ent.ocs()
            c_raw = ent.dxf.center
            cx_o, cy_o, cz_o = float(c_raw.x), float(c_raw.y), float(c_raw.z)
            r = float(ent.dxf.radius)
            sa = float(ent.dxf.start_angle)
            ea = float(ent.dxf.end_angle)
            sweep = (ea - sa) % 360.0 or 360.0
            steps = max(8, int(ceil(sweep / 6.0)))
            pts = []
            for k in range(steps + 1):
                ang = radians(sa + sweep * k / steps)
                wp = ocs.to_wcs((cx_o + r * cos(ang), cy_o + r * sin(ang), cz_o))
                pts.append((float(wp.x), float(wp.y)))
            return any(_segment_hits_box(pts[i], pts[i + 1], box, pad=pad) for i in range(len(pts) - 1))
        except Exception:
            return False
    if dt == "LINE":
        p0 = (float(ent.dxf.start.x), float(ent.dxf.start.y))
        p1 = (float(ent.dxf.end.x), float(ent.dxf.end.y))
        return _segment_hits_box(p0, p1, box, pad=pad)
    if dt in {"LWPOLYLINE", "POLYLINE"}:
        try:
            return any(_dxf_curve_hits_box(ve, box, pad=pad) for ve in ent.virtual_entities())
        except Exception:
            return False
    if dt == "SPLINE":
        try:
            pts_s = [(float(p.x), float(p.y)) for p in ent.flattening(0.25)]
            return any(_segment_hits_box(pts_s[i], pts_s[i + 1], box, pad=pad) for i in range(len(pts_s) - 1))
        except Exception:
            return False
    return False


def extract_dimension_text_and_line_geometry(
    entity: object | None,
    fallback_ann: AnnotationLayout | None = None,
    *,
    text_height_mm: float = 3.5,
    arrow_size_mm: float = 2.5,
    include_arrowheads: bool = False,
) -> tuple[tuple[Bounds, ...], tuple[tuple[tuple[float, float], tuple[float, float]], ...]]:
    """Return text boxes and dimension lines, optionally protecting rendered arrowheads as boxes."""
    if entity is not None and getattr(entity, "dxftype", lambda: "")() == "DIMENSION":
        dkind = fallback_ann.dim_kind if fallback_ann is not None else ""
        cache_key = (dkind, include_arrowheads)
        try:
            cached_dim = getattr(entity, "_cad_dim_geom_cache", None)
            if cached_dim is not None and cached_dim[0] == cache_key:
                return cached_dim[1]
        except Exception:
            pass
        t_boxes: list[Bounds] = []
        d_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
        try:
            ves = list(entity.virtual_entities())
        except Exception:
            ves = []
        for ve in ves:
            vtype = ve.dxftype()
            if vtype in {"MTEXT", "TEXT"}:
                ext = bbox.extents([ve])
                if ext.has_data:
                    mx0, my0 = float(ext.extmin.x), float(ext.extmin.y)
                    mx1, my1 = float(ext.extmax.x), float(ext.extmax.y)
                    inset = min(0.12, 0.1 * max(0.0, mx1 - mx0), 0.1 * max(0.0, my1 - my0))
                    t_boxes.append(Bounds(mx0 + inset, my0 + inset, max(mx0 + inset + 1e-4, mx1 - inset), max(my0 + inset + 1e-4, my1 - inset)))
            elif include_arrowheads and vtype in {"INSERT", "SOLID", "TRACE"}:
                # The rendered line ends at the arrow base. Its tip and flanks
                # are separate geometry and can be covered by a radial leader.
                ext = bbox.extents([ve])
                if ext.has_data:
                    t_boxes.append(_line_bounds((ext.extmin.x, ext.extmin.y), (ext.extmax.x, ext.extmax.y)))
            elif vtype == "LINE":
                x0, y0 = float(ve.dxf.start.x), float(ve.dxf.start.y)
                x1, y1 = float(ve.dxf.end.x), float(ve.dxf.end.y)
                if hypot(x1 - x0, y1 - y0) <= 1e-5:
                    continue
                # Separate dimension line body from orthogonal extension lines on linear dimensions
                if dkind == "aligned":
                    if abs(y1 - y0) <= 0.25:
                        d_segs.append(((x0, y0), (x1, y1)))
                elif dkind == "vertical":
                    if abs(x1 - x0) <= 0.25:
                        d_segs.append(((x0, y0), (x1, y1)))
                else:
                    d_segs.append(((x0, y0), (x1, y1)))
        if t_boxes or d_segs:
            res_dim = (tuple(t_boxes), tuple(d_segs))
            try:
                setattr(entity, "_cad_dim_geom_cache", (cache_key, res_dim))
            except Exception:
                pass
            return res_dim

    if fallback_ann is None or fallback_ann.kind != "dimension":
        return (), ()

    if fallback_ann.dim_kind in {"diameter", "radius"} and len(fallback_ann.points) >= 2:
        return (_radial_label_callout_box(fallback_ann),), ()

    if fallback_ann.dim_kind == "aligned" and len(fallback_ann.points) >= 2:
        p1_x, p2_x = float(fallback_ann.points[0][0]), float(fallback_ann.points[1][0])
        y_dim = float(fallback_ann.points[1][1])
        lo_x, hi_x = sorted((p1_x, p2_x))
        min_h_span = 2.2 * arrow_size_mm + len(fallback_ann.text) * text_height_mm * 0.75 + 3.0
        tw = max(text_height_mm * 1.4, len(fallback_ann.text) * text_height_mm * 0.68)
        th = text_height_mm * 1.15
        if (hi_x - lo_x) < min_h_span:
            h_off = arrow_size_mm * 1.8 + max(5.0, len(fallback_ann.text) * text_height_mm * 0.55)
            tx = hi_x + h_off
            tb = Bounds(tx - 0.5 * tw, y_dim - 0.5 * th, tx + 0.5 * tw, y_dim + 0.5 * th)
            segs = (((lo_x, y_dim), (hi_x, y_dim)),)
        else:
            tx = 0.5 * (lo_x + hi_x)
            tb = Bounds(tx - 0.5 * tw, y_dim - 0.5 * th, tx + 0.5 * tw, y_dim + 0.5 * th)
            segs = (
                ((lo_x, y_dim), (max(lo_x, tb.min_x - 0.3), y_dim)),
                ((min(hi_x, tb.max_x + 0.3), y_dim), (hi_x, y_dim)),
            )
        return (tb,), segs

    if fallback_ann.dim_kind == "vertical" and len(fallback_ann.points) >= 2:
        y0, y1 = float(fallback_ann.points[0][1]), float(fallback_ann.points[1][1])
        x_line = float(fallback_ann.points[1][0])
        lo_y, hi_y = sorted((y0, y1))
        min_v_span = 2.2 * arrow_size_mm + len(fallback_ann.text) * text_height_mm * 0.75 + 3.0
        th_v = max(text_height_mm * 1.4, len(fallback_ann.text) * text_height_mm * 0.68)
        tw_v = text_height_mm * 1.15
        if (hi_y - lo_y) < min_v_span:
            v_off = arrow_size_mm * 1.8 + max(5.0, len(fallback_ann.text) * text_height_mm * 0.55)
            ty = hi_y + v_off
            tb = Bounds(x_line - 0.5 * tw_v, ty - 0.5 * th_v, x_line + 0.5 * tw_v, ty + 0.5 * th_v)
            segs = (((x_line, lo_y), (x_line, hi_y)),)
        else:
            ty = 0.5 * (lo_y + hi_y)
            tb = Bounds(x_line - 0.5 * tw_v, ty - 0.5 * th_v, x_line + 0.5 * tw_v, ty + 0.5 * th_v)
            segs = (
                ((x_line, lo_y), (x_line, max(lo_y, tb.min_y - 0.3))),
                ((x_line, min(hi_y, tb.max_y + 0.3)), (x_line, hi_y)),
            )
        return (tb,), segs

    return (), ()


def dimension_text_overlaps_unrelated_view_contour(
    annotation: AnnotationLayout,
    dim_entities: Iterable[object],
    *,
    view: object,
    source_entities_with_indices: Iterable[tuple[int, object]],
    spec: DrawingSpec | None = None,
) -> bool:
    """Keep rendered text clear of unrelated outlines and radial labels clear of hidden edges."""
    if annotation.kind != "dimension" or annotation.owner_view != getattr(view, "name", None):
        return False

    target_idx: int | None = None
    if spec is not None and annotation.annotation_id.startswith("dimension-"):
        try:
            d_num = int(annotation.annotation_id.split("-", 1)[1])
            if 1 <= d_num <= len(spec.dimensions):
                target_idx = spec.dimensions[d_num - 1].target_entity_index
        except (ValueError, IndexError):
            target_idx = None

    text_boxes: list[Bounds] = []
    for dent in dim_entities:
        tbs, _ = extract_dimension_text_and_line_geometry(dent, annotation)
        text_boxes.extend(tbs)
    if not text_boxes:
        return False

    radial = annotation.dim_kind in {"diameter", "radius"}
    layers = {"OUTLINE", "HIDDEN"} if radial else {"OUTLINE"}
    # Undo the 0.12 mm text inset for radial labels and leave clearance for ink.
    pad = 0.20 if radial else 0.08
    for src_idx, src_ent in source_entities_with_indices:
        if target_idx is not None and src_idx == target_idx:
            continue
        if str(getattr(getattr(src_ent, "dxf", None), "layer", "")).upper() not in layers:
            continue
        if (
            target_idx is None
            and radial
            and len(annotation.points) >= 1
            and annotation.radius is not None
            and getattr(src_ent, "dxftype", lambda: "")() in {"CIRCLE", "ARC"}
        ):
            try:
                wc = src_ent.ocs().to_wcs(src_ent.dxf.center)
                if (
                    hypot(float(wc.x) - float(annotation.points[0][0]), float(wc.y) - float(annotation.points[0][1])) <= 0.35
                    and abs(float(src_ent.dxf.radius) - float(annotation.radius)) <= 0.35
                ):
                    continue
            except Exception:
                pass
        for tb in text_boxes:
            if _dxf_curve_hits_box(src_ent, tb, pad=pad):
                return True
    return False


def _validate_final_layout(
    plan: LayoutPlan,
    *,
    doc: ezdxf.document.Drawing | None = None,
    spans: tuple[tuple[int, int], ...] | None = None,
    spec: DrawingSpec | None = None,
) -> None:
    zones = {
        "printable": plan.printable_bounds,
        "title": plan.title_block_bounds,
        "technical": plan.technical_note_bounds,
        "parts": plan.parts_list.bounds,
    }
    views = {view.name: view.bounds for view in plan.views}
    views_obj = {view.name: view for view in plan.views}
    protected = (plan.title_block_bounds, plan.technical_note_bounds, plan.parts_list.bounds)
    msp_entities = list(doc.modelspace()) if doc is not None else []
    has_spans = spans is not None and len(spans) == len(plan.annotations) and doc is not None

    for view in plan.views:
        if view.geometry_bounds is not None and not _contains_geometry(view.bounds, view.geometry_bounds):
            raise _CollisionError(f"measured source geometry escaped view {view.name}")
    for ann_idx, annotation in enumerate(plan.annotations):
        if not plan.printable_bounds.contains(annotation.bounds):
            raise _CollisionError(f"annotation {annotation.annotation_id} escaped printable bounds")
        if annotation.owner_zone is not None:
            if not zones[annotation.owner_zone].contains(annotation.bounds):
                raise _CollisionError(f"annotation {annotation.annotation_id} escaped its {annotation.owner_zone} zone")
            continue
        if any(annotation.bounds.intersects(zone) for zone in protected):
            raise _CollisionError(f"outside annotation {annotation.annotation_id} entered a protected zone")
        for view_name, view_bounds in views.items():
            if annotation.bounds.intersects(view_bounds):
                if (
                    annotation.kind in {"dimension", "surface-roughness", "datum-symbol", "gdt-frame"}
                    and annotation.owner_view == view_name
                    and (
                        "own-view-feature" in annotation.allowed_contact
                        or "own-view-endpoint" in annotation.allowed_contact
                        or _shallow_edge_overlap(
                            annotation.bounds,
                            view_bounds,
                            plan.dimension_arrow_size_mm,
                        )
                    )
                ):
                    if has_spans and annotation.kind == "dimension":
                        assert spans is not None
                        s0, s1 = spans[ann_idx]
                        v_obj = views_obj[view_name]
                        src_pairs = [
                            (si, msp_entities[si])
                            for si in v_obj.source_indices
                            if 0 <= si < len(msp_entities)
                        ]
                        if dimension_text_overlaps_unrelated_view_contour(
                            annotation,
                            msp_entities[s0:s1],
                            view=v_obj,
                            source_entities_with_indices=src_pairs,
                            spec=spec,
                        ):
                            raise _CollisionError(
                                f"dimension {annotation.annotation_id} text overlapped unrelated contour in view {view_name}",
                                contour_dimension=ann_idx,
                            )
                    continue
                raise _CollisionError(f"annotation {annotation.annotation_id} collided with view {view_name}")

    for index, annotation in enumerate(plan.annotations):
        ent_a = msp_entities[spans[index][0]] if (has_spans and spans is not None and spans[index][1] - spans[index][0] == 1) else None
        for j_offset, other in enumerate(plan.annotations[index + 1 :], start=index + 1):
            ent_b = msp_entities[spans[j_offset][0]] if (has_spans and spans is not None and spans[j_offset][1] - spans[j_offset][0] == 1) else None
            if annotation.bounds.intersects(other.bounds) and not allowed_annotation_pair(
                annotation,
                other,
                first_entity=ent_a,
                second_entity=ent_b,
                text_height_mm=plan.dimension_text_height_mm,
                arrow_size_mm=plan.dimension_arrow_size_mm,
            ):
                raise _CollisionError(f"annotations {annotation.annotation_id} and {other.annotation_id} collide")
    leaders = [annotation for annotation in plan.annotations if annotation.kind == "leader" and len(annotation.points) >= 2]
    for index, leader in enumerate(leaders):
        for other in leaders[index + 1 :]:
            if leader.group_id != other.group_id and _segments_cross(leader.points[-2:], other.points[-2:]):
                raise _CollisionError(f"leaders {leader.annotation_id} and {other.annotation_id} cross")


def _radial_label_callout_box(ann: AnnotationLayout) -> Bounds:
    cx, cy = ann.points[0]
    ang = float(ann.points[1][0])
    ext = float(ann.points[1][1]) if len(ann.points[1]) > 1 else 0.0
    r = float(ann.radius or 8.0)
    # ezdxf `add_diameter_dim(..., angle=ang)` (when `ext <= 1e-6`) renders MTEXT at `ang + 180°`
    eff_ang = ang + 180.0 if (ann.dim_kind == "diameter" and ext <= 1e-6) else ang
    rad = radians(eff_ang)
    tip_r = (r + ext) if ext > 1e-6 else (r + (14.0 if ann.dim_kind == "diameter" else 10.0))
    lx = cx + tip_r * cos(rad)
    ly = cy + tip_r * sin(rad)
    tw = max(7.0, len(ann.text) * 2.5)
    th = 4.8
    return Bounds(lx - 0.5 * tw, ly - 0.5 * th, lx + 0.5 * tw, ly + 0.5 * th)


def allowed_annotation_pair(
    first: AnnotationLayout | None,
    second: AnnotationLayout | None,
    *,
    first_entity: object | None = None,
    second_entity: object | None = None,
    text_height_mm: float = 3.5,
    arrow_size_mm: float = 2.5,
) -> bool:
    """Shared GB/T 4458.4 collision exemption logic used identically by `annotations.py` and `checks.py`."""
    if first is None or second is None:
        return False
    if first.kind == "frame" and first.owner_zone == "printable":
        return True
    if second.kind == "frame" and second.owner_zone == "printable":
        return True
    if first.kind == "frame" and second.owner_zone == first.owner_zone:
        return True
    if second.kind == "frame" and first.owner_zone == second.owner_zone:
        return True
    if (
        first.kind == "table-grid"
        and second.kind == "table-grid"
        and first.owner_zone is not None
        and first.owner_zone == second.owner_zone
    ):
        return True
    if (
        first.kind == "gdt-frame"
        and second.kind == "gdt-frame"
        and first.owner_view is not None
        and first.owner_view == second.owner_view
        and len(first.points) >= 2
        and len(second.points) >= 2
    ):
        fy1, bh1 = float(first.points[0][1]), float(first.points[1][1])
        fy2, bh2 = float(second.points[0][1]), float(second.points[1][1])
        if fy1 + bh1 + 0.4 <= fy2 or fy2 + bh2 + 0.4 <= fy1:
            return True
    if (
        first.kind == "dimension"
        and second.kind == "dimension"
        and first.owner_view is not None
        and first.owner_view == second.owner_view
    ):
        kinds = {first.dim_kind, second.dim_kind}
        radial_linear = bool(kinds & {"diameter", "radius"} and kinds & {"aligned", "vertical", "true_aligned"})
        tb1, dl1 = extract_dimension_text_and_line_geometry(
            first_entity, first, text_height_mm=text_height_mm, arrow_size_mm=arrow_size_mm,
            include_arrowheads=radial_linear,
        )
        tb2, dl2 = extract_dimension_text_and_line_geometry(
            second_entity, second, text_height_mm=text_height_mm, arrow_size_mm=arrow_size_mm,
            include_arrowheads=radial_linear,
        )
        # Hard invariant: dimension text boxes must NEVER collide with another dimension's text box or dimension line body!
        if any(b1.intersects(b2) for b1 in tb1 for b2 in tb2):
            return False
        if any(_segment_hits_box(s2[0], s2[1], b1, pad=0.1) for b1 in tb1 for s2 in dl2):
            return False
        if any(_segment_hits_box(s1[0], s1[1], b2, pad=0.1) for b2 in tb2 for s1 in dl1):
            return False

        if (kinds == {"aligned", "vertical"} and first.projection_extrema and second.projection_extrema
                and first_entity is not None and second_entity is not None and tb1 and tb2 and dl1 and dl2):
            # A bevel or a boss can make perpendicular extension lines
            # cross outside the outline. Check the actual rendered ink:
            # neither extension can cut a label, arrow or dimension line.
            ink1, all1 = extract_dimension_text_and_line_geometry(first_entity, include_arrowheads=True)
            ink2, all2 = extract_dimension_text_and_line_geometry(second_entity, include_arrowheads=True)
            if not (ink1 and ink2 and all1 and all2) or any(a.intersects(b) for a in ink1 for b in ink2):
                return False
            for ink, bodies, opposing in ((ink1, dl1, all2), (ink2, dl2, all1)):
                protected = (*ink, *(_line_bounds(*s) for s in bodies))
                if any(_segment_hits_box(*seg, box, pad=0.1) for seg in opposing for box in protected):
                    return False
            return True

        # 1. GB/T 4458.4 staggered tracks (`>= 7.5mm` track spacing) OR adjacent chain linear dimensions
        if first.dim_kind == "aligned" and second.dim_kind == "aligned" and len(first.points) >= 2 and len(second.points) >= 2:
            if abs(float(first.points[1][1]) - float(second.points[1][1])) >= 7.5:
                return True
            a0, a1 = sorted((float(first.points[0][0]), float(first.points[1][0])))
            b0, b1 = sorted((float(second.points[0][0]), float(second.points[1][0])))
            if (a1 <= b0 + 0.35 or b1 <= a0 + 0.35) and min(first.bounds.max_x, second.bounds.max_x) - max(first.bounds.min_x, second.bounds.min_x) <= 0.6:
                return True
        if first.dim_kind == "vertical" and second.dim_kind == "vertical" and len(first.points) >= 2 and len(second.points) >= 2:
            if abs(float(first.points[1][0]) - float(second.points[1][0])) >= 7.5:
                return True
            a0, a1 = sorted((float(first.points[0][1]), float(first.points[1][1])))
            b0, b1 = sorted((float(second.points[0][1]), float(second.points[1][1])))
            if (a1 <= b0 + 0.35 or b1 <= a0 + 0.35) and min(first.bounds.max_y, second.bounds.max_y) - max(first.bounds.min_y, second.bounds.min_y) <= 0.6:
                return True
        # 2. GB/T 4458.4 concentric diameter/radius dimensions crossing at shared circle center `(cx, cy)`
        #    ONLY allowed when angular rays are separated by >= 18 deg (mod 180) AND text callout boxes are disjoint!
        if (
            first.dim_kind in {"diameter", "radius"}
            and second.dim_kind in {"diameter", "radius"}
            and len(first.points) >= 2
            and len(second.points) >= 2
        ):
            dx_c = float(first.points[0][0]) - float(second.points[0][0])
            dy_c = float(first.points[0][1]) - float(second.points[0][1])
            if dx_c * dx_c + dy_c * dy_c <= 1.0:
                ang_diff = abs(float(first.points[1][0]) - float(second.points[1][0])) % 180.0
                sep_deg = min(ang_diff, 180.0 - ang_diff)
                if sep_deg >= 18.0 and not _radial_label_callout_box(first).intersects(_radial_label_callout_box(second)):
                    return True
            elif dl1 and dl2 and not any(_segments_cross(s1, s2) for s1 in dl1 for s2 in dl2):
                return True
        # 3. Radial + linear dimension in the same view whose rendered text boxes AND leader/dimension lines are completely disjoint
        if (
            first_entity is not None
            and second_entity is not None
            and radial_linear
            and dl1
            and dl2
            and not any(_segments_cross(s1, s2) for s1 in dl1 for s2 in dl2)
        ):
            return True
    if first.group_id != second.group_id:
        return False
    if (
        first.annotation_id
        and first.annotation_id == second.annotation_id
        and first.kind in {"surface-roughness", "datum-symbol", "gdt-frame"}
    ):
        return True
    kinds = {first.kind, second.kind}
    if kinds == {"balloon", "balloon-text"}:
        return "own-balloon-text" in first.allowed_contact or "own-balloon-text" in second.allowed_contact
    if kinds == {"balloon", "leader"}:
        return "own-leader" in first.allowed_contact or "own-leader" in second.allowed_contact
    return first.owner_zone is not None


_allowed_pair = allowed_annotation_pair


def _shallow_edge_overlap(first: Bounds, second: Bounds, maximum: float) -> bool:
    overlap_x = min(first.max_x, second.max_x) - max(first.min_x, second.min_x)
    overlap_y = min(first.max_y, second.max_y) - max(first.min_y, second.min_y)
    return overlap_x > 0 and overlap_y > 0 and min(overlap_x, overlap_y) <= maximum + 1e-8


def _segments_cross(
    first: tuple[tuple[float, float], ...], second: tuple[tuple[float, float], ...]
) -> bool:
    a, b = first
    c, d = second

    def orientation(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    return orientation(a, b, c) * orientation(a, b, d) < 0 and orientation(c, d, a) * orientation(c, d, b) < 0


def _contains_geometry(bounds: Bounds, geometry: GeometryBounds) -> bool:
    tolerance = 1e-8
    return bounds.min_x - tolerance <= geometry.min_x and bounds.min_y - tolerance <= geometry.min_y and geometry.max_x <= bounds.max_x + tolerance and geometry.max_y <= bounds.max_y + tolerance


def _style_font_compatible(style: object, expected_font: str, expected_bigfont: str, raw_font: str) -> bool:
    return dxf_style_matches_font_pair(
        style,
        expected_font,
        expected_bigfont,
        allow_unpaired_raw=raw_font,
        exact_font_case=True,
    )


def _validate_existing_resources(
    doc: ezdxf.document.Drawing,
    plan: LayoutPlan,
    fonts: Mapping[str, ResolvedFont] | None,
) -> None:
    text_pair = _resolved_style_font_pair(fonts, "TEXT")
    dim_pair = _resolved_style_font_pair(fonts, "DIM")
    if text_pair is None or dim_pair is None:
        raise ValueError("verified TEXT and DIM font selections are required")
    layers = {name: (linetype, lineweight, color) for name, linetype, lineweight, color in plan.layer_styles}
    for linetype in sorted({values[0] for values in layers.values()}):
        if linetype.casefold() == "continuous" or linetype not in doc.linetypes:
            continue
        expected = _normalized_pattern(_LINETYPE_PATTERNS.get(linetype, [0.5, -0.25])[1:])
        actual = _normalized_pattern([tag.value for tag in doc.linetypes.get(linetype).pattern_tags.tags if tag.code == 49])
        if actual != expected:
            raise ValueError(f"existing {linetype} linetype pattern conflicts with the layout standard")
    for name, (linetype, lineweight, color) in layers.items():
        if name not in doc.layers:
            continue
        layer = doc.layers.get(name)
        if layer.color != color:
            raise ValueError(f"existing {name} layer color conflicts with the layout standard")
        if layer.dxf.linetype.casefold() != linetype.casefold():
            raise ValueError(f"existing {name} layer linetype conflicts with the layout standard")
        if layer.dxf.lineweight != round(lineweight * 100):
            raise ValueError(f"existing {name} layer lineweight conflicts with the layout standard")

    styles = {name: (font, height, width) for name, font, height, width in plan.text_styles}
    for name, (font, height, width) in styles.items():
        if name not in doc.styles:
            continue
        style = doc.styles.get(name)
        if font == "project-default":
            exp_font, exp_big, raw_f = text_pair
        else:
            exp_font, exp_big = normalize_shx_font_pair(font)
            raw_f = font
        if not _style_font_compatible(style, exp_font, exp_big, raw_f):
            raise ValueError(f"existing {name} text style font conflicts with the layout standard")
        if not isclose(style.dxf.height, height, abs_tol=1e-9):
            raise ValueError(f"existing {name} text style height conflicts with the layout standard")
        if not isclose(style.dxf.width, width, abs_tol=1e-9):
            raise ValueError(f"existing {name} text style width conflicts with the layout standard")
    if "DIM" in doc.styles:
        style = doc.styles.get("DIM")
        dim_exp_font, dim_exp_big, dim_raw_f = dim_pair
        if not _style_font_compatible(style, dim_exp_font, dim_exp_big, dim_raw_f):
            raise ValueError("existing DIM text style font conflicts with the verified DIM font")
        if not isclose(style.dxf.height, 0.0, abs_tol=1e-9):
            raise ValueError("existing DIM text style height conflicts with the layout standard")
        if not isclose(style.dxf.width, 1.0, abs_tol=1e-9):
            raise ValueError("existing DIM text style width conflicts with the layout standard")
    if "DIM" in doc.dimstyles:
        dimstyle = doc.dimstyles.get("DIM")
        expected = (("dimtxsty", dimstyle.dxf.dimtxsty, "DIM"), ("dimtxt", dimstyle.dxf.dimtxt, plan.dimension_text_height_mm), ("dimgap", dimstyle.dxf.dimgap, plan.dimension_gap_mm), ("dimasz", dimstyle.dxf.dimasz, plan.dimension_arrow_size_mm), ("dimtad", dimstyle.dxf.dimtad, 0))
        for field, actual, wanted in expected:
            equal = actual == wanted if isinstance(wanted, str) else isclose(actual, wanted, abs_tol=1e-9)
            if not equal:
                raise ValueError(f"existing DIM dimension style {field} conflicts with the layout plan")
        if (
            plan.linear_dimension_decimals is not None
            and dimstyle.dxf.hasattr("dimdec")
            and doc.ezdxf_metadata().get("CAD_SKILL_UNSET_DIMDEC") != "1"
            and int(dimstyle.dxf.dimdec) != int(plan.linear_dimension_decimals)
        ):
            raise ValueError("existing DIM dimension style dimdec conflicts with the layout plan")


def _install_missing_resources(
    doc: ezdxf.document.Drawing,
    plan: LayoutPlan,
    fonts: Mapping[str, ResolvedFont] | None,
) -> None:
    text_pair = _resolved_style_font_pair(fonts, "TEXT")
    dim_pair = _resolved_style_font_pair(fonts, "DIM")
    assert text_pair is not None and dim_pair is not None
    layers = {name: (linetype, lineweight, color) for name, linetype, lineweight, color in plan.layer_styles}
    for name in sorted({value[0] for value in layers.values()}):
        if name.casefold() != "continuous" and name not in doc.linetypes:
            doc.linetypes.add(name, pattern=_LINETYPE_PATTERNS.get(name, [0.5, -0.25]), description=f"{name} generated")
    for name, (linetype, lineweight, color) in layers.items():
        if name not in doc.layers:
            doc.layers.add(name, color=color, linetype=linetype, lineweight=round(lineweight * 100))
    styles = {name: (font, height, width) for name, font, height, width in plan.text_styles}
    for name, (font, height, width) in styles.items():
        if font == "project-default":
            exp_font, exp_big, _ = text_pair
        else:
            exp_font, exp_big = normalize_shx_font_pair(font)
        if name not in doc.styles:
            s_attribs: dict[str, object] = {"height": height, "width": width}
            if exp_big:
                s_attribs["bigfont"] = exp_big
            doc.styles.add(name, font=exp_font, dxfattribs=s_attribs)
        elif exp_big:
            st = doc.styles.get(name)
            if not str(st.dxf.get("bigfont", "") or "").strip():
                st.dxf.font = exp_font
                st.dxf.bigfont = exp_big
    dim_exp_font, dim_exp_big, _ = dim_pair
    if "DIM" not in doc.styles:
        d_attribs: dict[str, object] = {"height": 0.0, "width": 1.0}
        if dim_exp_big:
            d_attribs["bigfont"] = dim_exp_big
        doc.styles.add("DIM", font=dim_exp_font, dxfattribs=d_attribs)
    elif dim_exp_big:
        st_dim = doc.styles.get("DIM")
        if not str(st_dim.dxf.get("bigfont", "") or "").strip():
            st_dim.dxf.font = dim_exp_font
            st_dim.dxf.bigfont = dim_exp_big
    if "DIM" not in doc.dimstyles:
        ds_attribs: dict[str, object] = {
            "dimtxsty": "DIM",
            "dimtxt": plan.dimension_text_height_mm,
            "dimgap": plan.dimension_gap_mm,
            "dimasz": plan.dimension_arrow_size_mm,
            "dimtad": 0,
        }
        if plan.linear_dimension_decimals is not None:
            ds_attribs["dimdec"] = int(plan.linear_dimension_decimals)
            ds_attribs["dimzin"] = 0
        doc.dimstyles.add("DIM", dxfattribs=ds_attribs)
    elif plan.linear_dimension_decimals is not None:
        ds_existing = doc.dimstyles.get("DIM")
        ds_existing.dxf.dimdec = int(plan.linear_dimension_decimals)
        ds_existing.dxf.dimzin = 0
        if "CAD_SKILL_UNSET_DIMDEC" in doc.ezdxf_metadata():
            del doc.ezdxf_metadata()["CAD_SKILL_UNSET_DIMDEC"]
    render_roles = ",".join(role for role in ("TEXT", "DIM") if fonts and fonts[role].requires_render_verification)
    if render_roles:
        doc.ezdxf_metadata()["LAYOUT_FONT_ROLES_REQUIRING_RENDER_VERIFICATION"] = render_roles


def _validate_plan_scales(plan: LayoutPlan, requested_scale: str) -> None:
    for view in plan.views:
        if (
            not isfinite(view.scale)
            or view.scale <= 0.0
            or abs(view.scale) < float_info.min
        ):
            raise LayoutOverflowError(
                requested_scale,
                "representable-scale-required",
                reason="scale-not-representable",
            )


def _normalized_pattern(values: list[float]) -> tuple[float, ...]:
    total = sum(abs(value) for value in values)
    return () if total == 0 else tuple(round(value / total, 9) for value in values)


def _verified_font(fonts: Mapping[str, ResolvedFont] | None, role: str) -> str | None:
    resolved = fonts.get(role) if fonts else None
    if resolved is None or resolved.primary is None or resolved.missing_characters:
        return None
    return resolved.primary_path.name if resolved.primary_path is not None else resolved.primary


def _resolved_style_font_pair(
    fonts: Mapping[str, ResolvedFont] | None, role: str
) -> tuple[str, str, str] | None:
    if _verified_font(fonts, role) is None or fonts is None:
        return None
    return resolved_font_style_pair(fonts[role])


def _transform_source_entities(
    doc: ezdxf.document.Drawing, plan: LayoutPlan, spec: DrawingSpec
) -> None:
    source_entities = tuple(spec.geometry.entities)
    if not source_entities:
        return
    drawing_entities = list(doc.modelspace())
    if len(drawing_entities) < len(source_entities):
        raise ValueError("document does not contain the source geometry required by the layout plan")
    for view in plan.views:
        if view.source_indices:
            matrix = Matrix44.chain(
                Matrix44.scale(view.scale, view.scale, 1.0),
                Matrix44.translate(view.translation[0], view.translation[1], 0.0),
            )
            for index in view.source_indices:
                drawing_entities[index].transform(matrix)


def _projected_origins(annotation: AnnotationLayout, plan: LayoutPlan):
    """Select the exposed ends nearest the final dimension line, in sheet millimetres."""
    view = next(v for v in plan.views if v.name == annotation.owner_view)
    points = [(x * view.scale + view.translation[0], y * view.scale + view.translation[1])
              for x, y in annotation.projection_extrema]
    axis = 0 if annotation.dim_kind == "vertical" else 1
    line = annotation.points[1][axis]
    return tuple(min(pair, key=lambda p: abs(p[axis] - line)) for pair in (points[:2], points[2:]))


def _shaft_extension_gap(modelspace, plan, annotation, p1, p2) -> float:
    """Clear the plotted outline ink without moving the measured endpoints."""
    axis = 0 if annotation.dim_kind == "vertical" else 1
    target = annotation.points[1][axis]
    width = {name: weight for name, _, weight, _ in plan.layer_styles}
    # The projected shoulder can be less than a pen width from the new
    # extension line even when the line centres never intersect.
    pad = (width["OUTLINE"] + width["DIM"]) / 2 + 0.20
    view = next(v for v in plan.views if v.name == annotation.owner_view)
    outlines = [modelspace[i] for i in view.source_indices if modelspace[i].dxf.layer == "OUTLINE"]
    gap = max(0.75, pad)
    for point in (p1, p2):
        at = point[axis]
        sign = 1 if target > at else -1
        end = list(point)
        end[axis] = target

        def overlaps(distance, curves):
            start = list(point)
            start[axis] = at + sign * distance
            box = _line_bounds(start, end)
            return [e for e in curves if _dxf_curve_hits_box(e, box, pad)]

        limit = abs(target - at) - 2.0  # keep a visible extension before the arrow
        if gap > limit:
            raise LayoutOverflowError("shaft", "larger-sheet-required")
        near = overlaps(gap, outlines)
        if not near:
            continue
        if overlaps(limit, near):
            raise LayoutOverflowError("shaft", "larger-sheet-required")
        while limit - gap > 0.02:
            middle = (gap + limit) / 2
            if overlaps(middle, near):
                gap = middle
            else:
                limit = middle
        gap = limit
    return gap


def _emit_shaft(modelspace, annotation: AnnotationLayout, plan: LayoutPlan) -> None:
    """Point at the shoulder, or span the verified band between two steps."""
    view = next(v for v in plan.views if v.name == annotation.owner_view)
    vertical = annotation.dim_kind == "vertical"
    axis = 0 if vertical else 1
    p1, p2 = _projected_origins(annotation, plan)
    base = [(a + b) / 2 for a, b in zip(p1, p2)]
    outside = annotation.shaft_station is None
    base[axis] = (annotation.points[1][axis] if outside
                  else annotation.shaft_station * view.scale + view.translation[axis])
    dimension = modelspace.add_linear_dim(
        base=tuple(base), p1=p1, p2=p2, angle=90.0 if vertical else 0.0,
        text=annotation.text, dimstyle="DIM", dxfattribs={"layer": annotation.layer},
    )
    if outside:
        dimension["dimexo"] = _shaft_extension_gap(modelspace, plan, annotation, p1, p2)
        width = abs(p2[1 - axis] - p1[1 - axis])
        minimum = 2.2 * plan.dimension_arrow_size_mm + len(annotation.text) * plan.dimension_text_height_mm * 0.75 + 3.0
        if width < minimum:
            # Leave the text on the free side, beyond both extension lines.
            positive = (base[axis] < p1[axis]) if vertical else (base[axis] > p1[axis])
            dimension["dimtix"] = 1
            dimension["dimtad"] = 1 if positive else 4
            dimension["dimgap"] = plan.dimension_text_height_mm * 0.6
            dimension["dimtmove"] = 0
    else:
        # The tips lie on the actual projected sides. Extension lines
        # would be exactly superimposed on the visible generators.
        dimension["dimse1"] = dimension["dimse2"] = 1
        width = abs(p2[1 - axis] - p1[1 - axis])
        lettering = (len(annotation.text) + 0.5) * plan.dimension_text_height_mm
        if width < lettering:
            # On a narrow step the dimension fits but the text crosses the
            # two sides. Keep the arrows on the measured section.
            location = list(base)
            location[1 - axis] = min(p1[1 - axis], p2[1 - axis]) - 2 * plan.dimension_arrow_size_mm - lettering / 2
            dimension.set_location(tuple(location), leader=False)
        elif width < lettering + 2 * plan.dimension_arrow_size_mm:
            dimension["dimtix"] = 1
            dimension["dimtad"] = 1
            dimension["dimgap"] = plan.dimension_text_height_mm * 0.5
    dimension.render()


def _gear_width_text_x(annotation: AnnotationLayout, plan: LayoutPlan, outside: float) -> float:
    """Fit a short web label between outside arrows, or clear the longer width extensions."""
    (a, _), (b, lane) = annotation.points[:2]
    clearance = len(annotation.text) * plan.dimension_text_height_mm * 0.425 + 0.8
    if abs(b - a) >= 2 * clearance:
        return (a + b) / 2
    edges = []
    for other in plan.annotations:
        if (other.kind == "dimension" and other.owner_view == annotation.owner_view
                and other.dim_kind == "aligned" and len(other.points) >= 2):
            (x0, start), (x1, end) = other.points[:2]
            if min(start, end) < lane < max(start, end):
                edges.extend((x0, x1))
    for x in sorted(edges):
        if abs(outside - x) < clearance:
            outside = x + clearance
    return outside


def _emit(modelspace: ezdxf.layouts.Modelspace, annotation: AnnotationLayout, plan: LayoutPlan,
          *, gear: bool = False) -> None:
    if annotation.kind == "frame":
        bounds = annotation.bounds
        modelspace.add_lwpolyline([(bounds.min_x, bounds.min_y), (bounds.max_x, bounds.min_y), (bounds.max_x, bounds.max_y), (bounds.min_x, bounds.max_y)], close=True, dxfattribs={"layer": annotation.layer})
    elif annotation.kind == "table-grid":
        modelspace.add_line(annotation.points[0], annotation.points[1], dxfattribs={"layer": annotation.layer})
    elif annotation.kind in _CENTERED_CELL_KINDS:
        style_heights = {name: h for name, _, h, _ in plan.text_styles}
        text_h = style_heights.get(annotation.style, plan.text_height_mm) or plan.text_height_mm
        modelspace.add_text(annotation.text, dxfattribs={"layer": annotation.layer, "style": annotation.style, "height": text_h}).set_placement(annotation.points[0])
    elif annotation.kind in {"notes-header", "parts-header", "view-label", "technical-note", "annotation", "balloon-text"}:
        modelspace.add_text(annotation.text, dxfattribs={"layer": annotation.layer, "style": annotation.style, "height": plan.text_height_mm}).set_placement(annotation.points[0])
    elif annotation.kind == "dimension":
        if annotation.shaft_diameter:
            _emit_shaft(modelspace, annotation, plan)
        elif annotation.dim_kind == "vertical":
            (x_edge, y0), (x_line, y1) = annotation.points
            p1, p2 = (_projected_origins(annotation, plan) if annotation.projection_extrema
                      else ((x_edge, y0), (x_edge, y1)))
            dimension = modelspace.add_linear_dim(
                base=(x_line, (y0 + y1) / 2.0),
                p1=p1,
                p2=p2,
                angle=90.0,
                text=annotation.text,
                dimstyle="DIM",
                dxfattribs={"layer": annotation.layer},
            )
            min_v_span = 2.2 * plan.dimension_arrow_size_mm + len(annotation.text) * plan.dimension_text_height_mm * 0.75 + 3.0
            if abs(y1 - y0) < min_v_span:
                v_off = plan.dimension_arrow_size_mm * 1.8 + max(5.0, len(annotation.text) * plan.dimension_text_height_mm * 0.55)
                dimension.set_location((x_line, max(y0, y1) + v_off), leader=False)
            dimension.render()
        elif annotation.dim_kind == "true_aligned":
            p1, p2 = annotation.points[0], annotation.points[1]
            dist = annotation.radius if annotation.radius is not None else -plan.dimension_gap_mm
            dimension = modelspace.add_aligned_dim(
                p1,
                p2,
                dist,
                text=annotation.text,
                dimstyle="DIM",
                dxfattribs={"layer": annotation.layer},
            )
            dimension.render()
        elif annotation.dim_kind == "diameter":
            center = annotation.points[0]
            angle_deg = annotation.points[1][0] if len(annotation.points) > 1 else 45.0
            extra_dist = float(annotation.points[1][1]) if len(annotation.points) > 1 and len(annotation.points[1]) > 1 else 0.0
            radius_val = annotation.radius if annotation.radius is not None else 10.0
            if extra_dist > 1e-6:
                rad_a = radians(angle_deg)
                loc_pt = (center[0] + (radius_val + extra_dist) * cos(rad_a), center[1] + (radius_val + extra_dist) * sin(rad_a))
                dimension = modelspace.add_diameter_dim(
                    center=center,
                    radius=radius_val,
                    location=loc_pt,
                    text=annotation.text,
                    dimstyle="DIM",
                    override={"dimtmove": 1, "dimtoh": 1},
                    dxfattribs={"layer": annotation.layer},
                )
            else:
                dimension = modelspace.add_diameter_dim(
                    center=center,
                    radius=radius_val,
                    angle=angle_deg,
                    text=annotation.text,
                    dimstyle="DIM",
                    dxfattribs={"layer": annotation.layer},
                )
            dimension.render()
        elif annotation.dim_kind == "radius":
            center = annotation.points[0]
            angle_deg = annotation.points[1][0] if len(annotation.points) > 1 else 45.0
            extra_dist = float(annotation.points[1][1]) if len(annotation.points) > 1 and len(annotation.points[1]) > 1 else 0.0
            radius_val = annotation.radius if annotation.radius is not None else 10.0
            if extra_dist > 1e-6:
                rad_a = radians(angle_deg)
                loc_pt = (center[0] + (radius_val + extra_dist) * cos(rad_a), center[1] + (radius_val + extra_dist) * sin(rad_a))
                dimension = modelspace.add_radius_dim(
                    center=center,
                    radius=radius_val,
                    location=loc_pt,
                    text=annotation.text,
                    dimstyle="DIM",
                    override={"dimtmove": 1, "dimtoh": 1},
                    dxfattribs={"layer": annotation.layer},
                )
            else:
                dimension = modelspace.add_radius_dim(
                    center=center,
                    radius=radius_val,
                    angle=angle_deg,
                    text=annotation.text,
                    dimstyle="DIM",
                    dxfattribs={"layer": annotation.layer},
                )
            dimension.render()
        else:
            p1_x = annotation.points[0][0]
            p2_x = annotation.points[1][0]
            y_ref = annotation.points[0][1]
            y_dim = annotation.points[1][1]
            if annotation.projection_extrema:
                # The two features may have different heights. Measure the
                # horizontal projection rather than the diagonal between them.
                p1, p2 = _projected_origins(annotation, plan)
                dimension = modelspace.add_linear_dim(
                    base=((p1_x + p2_x) / 2, y_dim), p1=p1, p2=p2, angle=0.0,
                    text=annotation.text, dimstyle="DIM", dxfattribs={"layer": annotation.layer},
                )
            else:
                dimension = modelspace.add_aligned_dim(
                    (p1_x, y_ref),
                    (p2_x, y_ref),
                    y_dim - y_ref,
                    text=annotation.text,
                    dimstyle="DIM",
                    dxfattribs={"layer": annotation.layer},
                )
            min_h_span = 2.2 * plan.dimension_arrow_size_mm + len(annotation.text) * plan.dimension_text_height_mm * 0.75 + 3.0
            if abs(p2_x - p1_x) < min_h_span:
                h_off = plan.dimension_arrow_size_mm * 1.8 + max(5.0, len(annotation.text) * plan.dimension_text_height_mm * 0.55)
                text_x = max(p1_x, p2_x) + h_off
                if gear:
                    text_x = _gear_width_text_x(annotation, plan, text_x)
                dimension.set_location((text_x, y_dim), leader=False)
            dimension.render()
    elif annotation.kind == "leader":
        modelspace.add_leader(annotation.points, dxfattribs={"layer": annotation.layer})
    elif annotation.kind == "balloon":
        modelspace.add_circle(annotation.points[0], annotation.radius, dxfattribs={"layer": annotation.layer})
    elif annotation.kind == "surface-roughness":
        _emit_surface_roughness(modelspace, annotation, plan)
    elif annotation.kind == "datum-symbol":
        _emit_datum_symbol(modelspace, annotation, plan)
    elif annotation.kind == "gdt-frame":
        _emit_gdt_frame(modelspace, annotation, plan)
    else:
        raise ValueError(f"unsupported planned annotation: {annotation.kind}")


def _style_width_factor(plan: LayoutPlan, style_name: str = "normal") -> float:
    for name, _, _, wf in plan.text_styles:
        if name == style_name and wf > 0:
            return float(wf)
    return 0.8


def _emit_surface_roughness(
    modelspace: ezdxf.layouts.Modelspace,
    annotation: AnnotationLayout,
    plan: LayoutPlan,
) -> None:
    s30 = 0.5773502691896257
    tx, ty = annotation.points[0]
    is_general = annotation.dim_kind.startswith("general-")
    machined = annotation.dim_kind.endswith("machined") and not annotation.dim_kind.endswith("unmachined")
    h1 = 3.8 if is_general else 3.2
    h2 = 7.8 if is_general else 6.8
    if len(annotation.points) >= 2:
        shelf_len, sym_h = annotation.points[1]
    else:
        sym_h = min(2.6, plan.text_height_mm * 0.80)
        shelf_len = 10.5
    lyr = annotation.layer
    wf = _style_width_factor(plan, "normal")

    p_left = (tx - h1 * s30, ty + h1)
    p_tip = (tx, ty)
    p_right_mid = (tx + h1 * s30, ty + h1)
    p_right_top = (tx + h2 * s30, ty + h2)
    p_shelf_end = (p_right_top[0] + shelf_len, ty + h2)

    if is_general and "|" in annotation.text:
        prefix, val_text = annotation.text.split("|", 1)
        modelspace.add_text(
            prefix,
            dxfattribs={"layer": "TEXT", "style": "normal", "height": plan.text_height_mm, "width": wf},
        ).set_placement((p_left[0] - 1.2, ty + h1 - 0.8), align=TextEntityAlignment.BOTTOM_RIGHT)
    else:
        val_text = annotation.text

    # GB/T 131-2006 60-degree surface roughness symbol WITH right horizontal shelf (zero line crossing text!)
    modelspace.add_lwpolyline([p_left, p_tip, p_right_top, p_shelf_end], close=False, dxfattribs={"layer": lyr})
    if machined:
        modelspace.add_line(p_left, p_right_mid, dxfattribs={"layer": lyr})
    else:
        modelspace.add_circle((tx, ty + h1 * 0.65), h1 * 0.28, dxfattribs={"layer": lyr})

    if annotation.dim_kind.startswith("shelf-") and len(annotation.points) >= 3:
        sx, sy = annotation.points[2]
        modelspace.add_line((p_left[0] - 0.4, sy), (sx, sy), dxfattribs={"layer": lyr})
        # Crisp filled arrowhead touching exact left OUTLINE contour
        arr_pts = [(sx - 2.1, sy + 0.65), (sx - 2.1, sy - 0.65), (sx, sy)]
        modelspace.add_solid(arr_pts, dxfattribs={"layer": lyr})
        modelspace.add_lwpolyline(arr_pts, close=True, dxfattribs={"layer": lyr})

    # Place Ra parameter value cleanly UNDER the horizontal shelf and strictly RIGHT of the 60-deg stroke!
    modelspace.add_text(
        val_text,
        dxfattribs={"layer": "TEXT", "style": "normal", "height": sym_h, "width": wf},
    ).set_placement((p_right_top[0] + 0.45, ty + h2 - sym_h - 0.8))


def _emit_datum_symbol(
    modelspace: ezdxf.layouts.Modelspace,
    annotation: AnnotationLayout,
    plan: LayoutPlan,
) -> None:
    ax, ay = annotation.points[0]
    box_s = 6.2
    lyr = annotation.layer
    wf = _style_width_factor(plan, "normal")
    side = 1.0 if annotation.dim_kind == "right" else -1.0
    # GB/T 1182 solid-filled datum triangle flush (0.00 mm gap) on OUTLINE vertical surface at (ax, ay)
    tri = [(ax, ay - 2.0), (ax, ay + 2.0), (ax + side * 3.4, ay)]
    modelspace.add_solid(tri, dxfattribs={"layer": lyr})
    modelspace.add_lwpolyline(tri, close=True, dxfattribs={"layer": lyr})
    # Stem + boxed datum letter
    if side > 0:
        bx0 = ax + 6.2
        bx1 = bx0 + box_s
        modelspace.add_line((ax + 3.4, ay), (bx0, ay), dxfattribs={"layer": lyr})
    else:
        bx1 = ax - 6.2
        bx0 = bx1 - box_s
        modelspace.add_line((ax - 3.4, ay), (bx1, ay), dxfattribs={"layer": lyr})
    modelspace.add_lwpolyline(
        [(bx0, ay - box_s / 2.0), (bx1, ay - box_s / 2.0), (bx1, ay + box_s / 2.0), (bx0, ay + box_s / 2.0)],
        close=True,
        dxfattribs={"layer": lyr},
    )
    txt_h = min(3.2, plan.text_height_mm * 0.92)
    modelspace.add_text(
        annotation.text,
        dxfattribs={"layer": "TEXT", "style": "normal", "height": txt_h, "width": wf},
    ).set_placement(((bx0 + bx1) / 2.0, ay), align=TextEntityAlignment.MIDDLE_CENTER)


def _emit_gdt_frame(
    modelspace: ezdxf.layouts.Modelspace,
    annotation: AnnotationLayout,
    plan: LayoutPlan,
) -> None:
    fx0, fy0 = annotation.points[0]
    tol_w, box_h = annotation.points[1]
    parts = annotation.text.split("|")
    sym_kind = parts[0] if parts else "perpendicularity"
    tol_txt = parts[1] if len(parts) >= 2 else "0.02"
    refs = parts[2:] if len(parts) > 2 else []
    total_w = box_h + tol_w + len(refs) * box_h
    lyr = annotation.layer
    wf = _style_width_factor(plan, "normal")

    # Outer rectangular feature control frame
    modelspace.add_lwpolyline(
        [(fx0, fy0), (fx0 + total_w, fy0), (fx0 + total_w, fy0 + box_h), (fx0, fy0 + box_h)],
        close=True,
        dxfattribs={"layer": lyr},
    )
    # Compartment vertical dividers
    x_div1 = fx0 + box_h
    modelspace.add_line((x_div1, fy0), (x_div1, fy0 + box_h), dxfattribs={"layer": lyr})
    x_cur = x_div1 + tol_w
    for _ in refs:
        modelspace.add_line((x_cur, fy0), (x_cur, fy0 + box_h), dxfattribs={"layer": lyr})
        x_cur += box_h

    # Compartment 1: crisp ISO 1101 / GB/T 1182 vector geometric symbol (font-independent!)
    icx = fx0 + box_h / 2.0
    icy = fy0 + box_h / 2.0
    sym_norm = sym_kind.strip().lower()
    if sym_norm in {"coaxiality", "concentricity", "◎"}:
        modelspace.add_circle((icx, icy), 1.8, dxfattribs={"layer": lyr})
        modelspace.add_circle((icx, icy), 0.9, dxfattribs={"layer": lyr})
    elif sym_norm in {"parallelism", "∥", "//"}:
        modelspace.add_line((icx - 1.6, icy - 1.6), (icx - 0.2, icy + 1.6), dxfattribs={"layer": lyr})
        modelspace.add_line((icx + 0.2, icy - 1.6), (icx + 1.6, icy + 1.6), dxfattribs={"layer": lyr})
    elif sym_norm in {"runout", "↗"}:
        modelspace.add_line((icx - 1.6, icy - 1.6), (icx + 1.5, icy + 1.5), dxfattribs={"layer": lyr})
        modelspace.add_lwpolyline([(icx + 0.4, icy + 1.4), (icx + 1.5, icy + 1.5), (icx + 1.4, icy + 0.4)], close=False, dxfattribs={"layer": lyr})
    elif sym_norm in {"total_runout", "⌰"}:
        modelspace.add_line((icx - 1.8, icy - 1.4), (icx - 0.2, icy + 1.4), dxfattribs={"layer": lyr})
        modelspace.add_line((icx + 0.0, icy - 1.4), (icx + 1.6, icy + 1.4), dxfattribs={"layer": lyr})
        modelspace.add_lwpolyline([(icx - 0.9, icy + 1.2), (icx - 0.2, icy + 1.4), (icx - 0.2, icy + 0.7)], close=False, dxfattribs={"layer": lyr})
        modelspace.add_lwpolyline([(icx + 0.9, icy + 1.2), (icx + 1.6, icy + 1.4), (icx + 1.6, icy + 0.7)], close=False, dxfattribs={"layer": lyr})
    elif sym_norm in {"flatness", "▱", "⏥", "□"}:
        modelspace.add_lwpolyline(
            [(icx - 1.9, icy - 1.2), (icx + 1.0, icy - 1.2), (icx + 1.9, icy + 1.2), (icx - 1.0, icy + 1.2)],
            close=True,
            dxfattribs={"layer": lyr},
        )
    elif sym_norm in {"straightness", "—", "―", "⏤"}:
        modelspace.add_line((icx - 1.9, icy), (icx + 1.9, icy), dxfattribs={"layer": lyr})
    elif sym_norm in {"roundness", "circularity", "○", "◯", "〇"}:
        modelspace.add_circle((icx, icy), 1.65, dxfattribs={"layer": lyr})
    elif sym_norm in {"cylindricity", "⌭"}:
        modelspace.add_circle((icx, icy), 1.25, dxfattribs={"layer": lyr})
        modelspace.add_line((icx - 2.0, icy - 1.5), (icx - 0.5, icy + 1.5), dxfattribs={"layer": lyr})
        modelspace.add_line((icx + 0.5, icy - 1.5), (icx + 2.0, icy + 1.5), dxfattribs={"layer": lyr})
    elif sym_norm in {"profile_line", "⌒"}:
        modelspace.add_arc((icx, icy - 0.7), 1.8, 0.0, 180.0, dxfattribs={"layer": lyr})
    elif sym_norm in {"profile_surface", "⌓"}:
        modelspace.add_arc((icx, icy - 0.7), 1.8, 0.0, 180.0, dxfattribs={"layer": lyr})
        modelspace.add_line((icx - 1.8, icy - 0.7), (icx + 1.8, icy - 0.7), dxfattribs={"layer": lyr})
    elif sym_norm in {"position", "⌖", "⊕"}:
        modelspace.add_circle((icx, icy), 1.4, dxfattribs={"layer": lyr})
        modelspace.add_line((icx - 1.9, icy), (icx + 1.9, icy), dxfattribs={"layer": lyr})
        modelspace.add_line((icx, icy - 1.9), (icx, icy + 1.9), dxfattribs={"layer": lyr})
    elif sym_norm in {"symmetry", "⌯", "≡"}:
        modelspace.add_line((icx - 1.9, icy), (icx + 1.9, icy), dxfattribs={"layer": lyr})
        modelspace.add_line((icx - 1.2, icy + 1.1), (icx + 1.2, icy + 1.1), dxfattribs={"layer": lyr})
        modelspace.add_line((icx - 1.2, icy - 1.1), (icx + 1.2, icy - 1.1), dxfattribs={"layer": lyr})
    elif sym_norm in {"angularity", "∠"}:
        modelspace.add_line((icx - 1.8, icy - 1.4), (icx + 1.8, icy - 1.4), dxfattribs={"layer": lyr})
        modelspace.add_line((icx - 1.8, icy - 1.4), (icx + 1.6, icy + 1.4), dxfattribs={"layer": lyr})
    else:  # perpendicularity
        modelspace.add_line((icx - 1.8, icy - 1.5), (icx + 1.8, icy - 1.5), dxfattribs={"layer": lyr})
        modelspace.add_line((icx, icy - 1.5), (icx, icy + 1.8), dxfattribs={"layer": lyr})

    txt_h = min(2.8, plan.text_height_mm * 0.84)
    modelspace.add_text(
        tol_txt,
        dxfattribs={"layer": "TEXT", "style": "normal", "height": txt_h, "width": wf},
    ).set_placement((x_div1 + tol_w / 2.0, icy), align=TextEntityAlignment.MIDDLE_CENTER)

    rx = x_div1 + tol_w
    for r_lbl in refs:
        modelspace.add_text(
            r_lbl,
            dxfattribs={"layer": "TEXT", "style": "normal", "height": txt_h, "width": wf},
        ).set_placement((rx + box_h / 2.0, icy), align=TextEntityAlignment.MIDDLE_CENTER)
        rx += box_h

    # GB/T 1182 orthogonal leader line + solid arrowhead touching the toleranced OUTLINE contour!
    if len(annotation.points) >= 3:
        x_tgt, y_tgt = annotation.points[2]
        side = annotation.points[3][0] if len(annotation.points) >= 4 else -1.0
        x_exit = (fx0 + total_w) if side > 0 else fx0
        modelspace.add_lwpolyline(
            [(x_exit, icy), (x_tgt, icy), (x_tgt, y_tgt)],
            close=False,
            dxfattribs={"layer": lyr},
        )
        arr_h = min(2.5, max(1.8, abs(icy - y_tgt) * 0.45))
        arr_w = arr_h * 0.34
        arr_tri = [(x_tgt - arr_w, y_tgt + arr_h), (x_tgt + arr_w, y_tgt + arr_h), (x_tgt, y_tgt)]
        modelspace.add_solid(arr_tri, dxfattribs={"layer": lyr})
        modelspace.add_lwpolyline(arr_tri, close=True, dxfattribs={"layer": lyr})


def _serialized(doc: ezdxf.document.Drawing) -> str:
    stream = StringIO()
    doc.write(stream)
    return stream.getvalue()


def _reload_document(doc: ezdxf.document.Drawing, content: str) -> None:
    # ezdxf resets the local creation field on load. An in-memory layout
    # reload also discards the filename needed to recover it on final save.
    # Carry forward the actual paired date without binding the work copy
    # back to the original file or estimating anything from its edit time.
    from cad_skill_core.dxf_metadata import _original_date

    created_local = _original_date(doc)
    if created_local is None:
        created_local = doc.header.get("$TDCREATE")
    doc.__init__()
    doc._load(tag_compiler(ascii_tags_loader(StringIO(content))))
    if created_local is not None:
        doc.header["$TDCREATE"] = created_local


def _clamp(value: float, minimum: float, maximum: float) -> float:
    return min(max(value, minimum), maximum)
