"""Deterministic R2018 millimetre DXF generation for declarative 2D geometry."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from math import isfinite
import os
from pathlib import Path
import tempfile
from typing import Iterable, Mapping

import ezdxf
from ezdxf import bbox, units
from ezdxf.math import arc_angle_span_deg
from ezdxf.sections.classes import ClassesSection
from ezdxf.tools.juliandate import juliandate

from cad_skill_core.fonts.models import ResolvedFont
from cad_skill_core.schema.models import DrawingSpec
from cad_skill_core.standards.profile import DrawingStandard

from .entities import (
    ArcEntity,
    CircleEntity,
    CircularEntity,
    ContourEntity,
    DimensionEntity,
    DrawingEntity,
    HatchEntity,
    LeaderEntity,
    LineEntity,
    MTextEntity,
    Point2D,
    PolylineEntity,
    SplineEntity,
    TextEntity,
)
from .contours import compile_contour


_FIXED_METADATA_DATE = juliandate(datetime(2000, 1, 1, 0, 0))
_FIXED_METADATA_GUID = "{00000000-0000-0000-0000-000000000000}"
_FIXED_EZDXF_MARKER = "0.0 @ 2000-01-01T00:00:00.000000+00:00"


@dataclass(frozen=True, slots=True)
class Bounds:
    """Axis-aligned bounds of the requested entities in millimetres."""

    min_x: float
    min_y: float
    max_x: float
    max_y: float


@dataclass(frozen=True, slots=True)
class GenerationResult:
    """The persisted DXF and deterministic summary of its requested geometry."""

    path: Path
    entity_counts: dict[str, int]
    extents: Bounds
    roles_requiring_render_verification: tuple[str, ...]


def mark_titleblock_item(entity: ezdxf.entities.DXFGraphic) -> None:
    """Preserve an authored title cell or divider on its original drafting layer."""
    appid = "CAD_TITLEBLOCK"
    if appid not in entity.doc.appids:
        entity.doc.appids.add(appid)
    role = "TITLEBLOCK_GRID" if entity.dxftype() == "LINE" else "TITLEBLOCK_FIELD"
    entity.set_xdata(appid, [(1000, role)])


def write_dxf(
    spec: DrawingSpec,
    standard: DrawingStandard,
    fonts: Mapping[str, ResolvedFont],
    output: Path,
) -> GenerationResult:
    """Write ``spec`` as a validated, re-openable R2018 millimetre DXF."""

    entities = tuple(spec.geometry.entities)
    if not entities:
        raise ValueError("geometry requires at least one entity")
    used_font_roles = _validate_entities(entities, standard, fonts)

    document = ezdxf.new("R2018")
    document.units = units.MM
    document.header["$INSUNITS"] = units.MM
    _add_linetypes(document, standard)
    _add_layers(document, standard)
    _add_styles(document, standard, fonts, spec=spec)
    modelspace = document.modelspace()

    counts: Counter[str] = Counter()
    for entity in entities:
        _emit_entity(modelspace, entity)
        counts[_dxf_type(entity)] += 1

    destination = Path(output)
    destination.parent.mkdir(parents=True, exist_ok=True)
    save_dxf_deterministic(document, destination)
    reopened = ezdxf.readfile(destination)
    auditor = reopened.audit()
    if auditor.has_errors:
        raise ValueError("generated DXF failed ezdxf audit")
    extents = _modelspace_bounds(reopened)
    roles_requiring_render_verification = tuple(
        role
        for role in used_font_roles
        if fonts[role].requires_render_verification
    )

    return GenerationResult(
        destination,
        dict(sorted(counts.items())),
        extents,
        roles_requiring_render_verification,
    )


def save_dxf_deterministic(
    document: ezdxf.document.Drawing, destination: Path
) -> None:
    """Persist a drawing with audit verification, normalized metadata, and atomic file replacement."""

    auditor = document.audit()
    if auditor.has_errors:
        raise ValueError(f"DXF document failed ezdxf audit ({len(auditor.errors)} errors)")
    _configure_deterministic_metadata(document)
    _canonicalize_dxf_class_order(document)
    dest = Path(destination)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="wb",
        dir=dest.parent,
        prefix=f".{dest.stem}-",
        suffix=".dxf",
        delete=False,
    ) as tf:
        tmp_path = Path(tf.name)
    try:
        document.saveas(tmp_path)
        os.replace(tmp_path, dest)
    finally:
        tmp_path.unlink(missing_ok=True)


def _canonicalize_dxf_class_order(document: ezdxf.document.Drawing) -> None:
    """Order the document-local CLASS table independently of hash randomization."""

    document.classes.add_required_classes(document.dxfversion)
    classes = document.classes.classes
    required = ClassesSection()
    required.add_required_classes(document.dxfversion)
    required_order = {key: index for index, key in enumerate(required.classes)}
    ordered = sorted(
        classes.items(),
        key=lambda item: (required_order.get(item[0], len(required_order)), item[0]),
    )
    classes.clear()
    classes.update(ordered)


def _configure_deterministic_metadata(document: ezdxf.document.Drawing) -> None:
    """Normalize volatile metadata on this document without global ezdxf state."""

    if getattr(document, "_cad_skill_deterministic_metadata", False):
        return

    update_metadata = document._update_metadata

    def fixed_update_metadata() -> None:
        update_metadata()
        document.header["$TDCREATE"] = _FIXED_METADATA_DATE
        document.header["$TDUCREATE"] = _FIXED_METADATA_DATE
        document.header["$TDUPDATE"] = _FIXED_METADATA_DATE
        document.header["$TDUUPDATE"] = _FIXED_METADATA_DATE
        document.header["$VERSIONGUID"] = _FIXED_METADATA_GUID
        document.header["$FINGERPRINTGUID"] = _FIXED_METADATA_GUID
        metadata = document.ezdxf_metadata()
        metadata["CREATED_BY_EZDXF"] = _FIXED_EZDXF_MARKER
        metadata["WRITTEN_BY_EZDXF"] = _FIXED_EZDXF_MARKER

    document._update_metadata = fixed_update_metadata
    document._cad_skill_deterministic_metadata = True


def _add_linetypes(document: ezdxf.document.Drawing, standard: DrawingStandard) -> None:
    patterns = {
        "CENTER": [2.0, 1.25, -0.25, 0.25, -0.25],
        "HIDDEN": [1.0, 0.5, -0.5],
    }
    for name in sorted({style.linetype for style in standard.layers.values()}):
        if name.casefold() == "continuous" or name in document.linetypes:
            continue
        pattern = patterns.get(name, [0.5, -0.25])
        document.linetypes.add(name, pattern=pattern, description=f"{name} generated")


def _add_layers(document: ezdxf.document.Drawing, standard: DrawingStandard) -> None:
    for name, style in sorted(standard.layers.items()):
        document.layers.add(
            name,
            color=style.color,
            linetype=style.linetype,
            lineweight=round(style.lineweight_mm * 100),
        )


def _add_styles(
    document: ezdxf.document.Drawing,
    standard: DrawingStandard,
    fonts: Mapping[str, ResolvedFont],
    *,
    spec: DrawingSpec | None = None,
) -> None:
    from cad_skill_core.fonts.style_map import normalize_shx_font_pair, resolved_font_style_pair

    text_pair = _selected_font_pair(fonts, "TEXT", resolved_font_style_pair)
    dimension_pair = _selected_font_pair(fonts, "DIM", resolved_font_style_pair)
    style_definitions: dict[str, tuple[str, str, float, float]] = {}
    for name, style in standard.text_styles.items():
        raw_style_font = str(style.font or "").strip()
        is_placeholder = raw_style_font.casefold() in {"", "project-default", "default", "auto"}
        if is_placeholder and text_pair is not None:
            s_font, s_big = text_pair[0], text_pair[1]
        else:
            s_font, s_big = normalize_shx_font_pair(style.font)
        style_definitions[name] = (s_font, s_big, style.height_mm, style.width_factor)

    dim_eff = dimension_pair or text_pair
    if dim_eff is not None:
        style_definitions["DIM"] = (dim_eff[0], dim_eff[1], 0.0, 1.0)
    else:
        style_definitions["DIM"] = ("project-default", "", 0.0, 1.0)

    for name, (font, bigfont, height, width) in sorted(style_definitions.items()):
        s_attribs: dict[str, object] = {"height": height, "width": width}
        if bigfont:
            s_attribs["bigfont"] = bigfont
        document.styles.add(
            name,
            font=font,
            dxfattribs=s_attribs,
        )

    ds_attribs: dict[str, object] = {
        "dimtxsty": "DIM",
        "dimtxt": standard.dimension.text_height_mm,
        "dimgap": standard.dimension.gap_mm,
        "dimasz": standard.dimension.arrow_size_mm,
        "dimtad": 0,
        "dimclrd": 256,
        "dimclre": 256,
        "dimclrt": 256,
    }
    raw_lin_dec = spec.geometry.parameters.get("linear_dimension_decimals") if spec is not None else None
    if isinstance(raw_lin_dec, int) and not isinstance(raw_lin_dec, bool) and 0 <= raw_lin_dec <= 6:
        ds_attribs["dimdec"] = int(raw_lin_dec)
        ds_attribs["dimzin"] = 0
    else:
        document.ezdxf_metadata()["CAD_SKILL_UNSET_DIMDEC"] = "1"
    document.dimstyles.add("DIM", dxfattribs=ds_attribs)


def _selected_font_pair(
    fonts: Mapping[str, ResolvedFont],
    role: str,
    pair_fn,
) -> tuple[str, str, str] | None:
    resolved = fonts.get(role)
    if resolved is None:
        return None
    if resolved.missing_characters or resolved.primary is None:
        raise ValueError(f"{role} font selection is not verified")
    return pair_fn(resolved)


def _selected_font(fonts: Mapping[str, ResolvedFont], role: str) -> str | None:
    resolved = fonts.get(role)
    if resolved is None:
        return None
    if resolved.missing_characters or resolved.primary is None:
        raise ValueError(f"{role} font selection is not verified")
    return resolved.primary_path.name if resolved.primary_path is not None else resolved.primary


def _validate_entities(
    entities: Iterable[DrawingEntity],
    standard: DrawingStandard,
    fonts: Mapping[str, ResolvedFont],
) -> tuple[str, ...]:
    used_font_roles: set[str] = set()
    for entity in entities:
        if entity.layer not in standard.layers:
            raise ValueError(f"unknown layer: {entity.layer}")
        _validate_entity_numbers(entity)
        _validate_entity_length(entity)
        if isinstance(entity, (TextEntity, MTextEntity)) and entity.style not in standard.text_styles:
            raise ValueError(f"unknown text style: {entity.style}")
        if isinstance(entity, (TextEntity, MTextEntity)):
            used_font_roles.add("TEXT")
        if isinstance(entity, DimensionEntity):
            used_font_roles.add("DIM")
    roles = tuple(sorted(used_font_roles))
    for role in roles:
        _required_font(fonts, role)
    return roles


def _required_font(fonts: Mapping[str, ResolvedFont], role: str) -> ResolvedFont:
    resolved = fonts.get(role)
    if resolved is None:
        raise ValueError(f"missing {role} font selection")
    if resolved.missing_characters or resolved.primary is None:
        raise ValueError(f"{role} font selection is not verified")
    return resolved


def _validate_entity_numbers(entity: DrawingEntity) -> None:
    for value in _numbers(entity):
        if not isfinite(value):
            raise ValueError("coordinates and geometry values must be finite")
    if isinstance(entity, (CircleEntity, ArcEntity, CircularEntity)) and entity.radius < 0:
        raise ValueError("negative radius is not allowed")
    if isinstance(entity, CircularEntity) and not 0 < entity.sweep <= 360:
        raise ValueError("circular sweep must be greater than zero and at most 360 degrees")
    if isinstance(entity, CircularEntity) and not entity.is_full_circle:
        start = entity.start_angle % 360.0
        if arc_angle_span_deg(start, (start + entity.sweep) % 360.0) == 0:
            raise ValueError("circular arc collapses at native angle precision")
    if isinstance(entity, (TextEntity, MTextEntity)) and entity.height <= 0:
        raise ValueError("zero-length geometry is not allowed")
    if isinstance(entity, MTextEntity) and entity.width is not None and entity.width <= 0:
        raise ValueError("zero-length geometry is not allowed")


def _numbers(entity: DrawingEntity) -> Iterable[float]:
    values = entity.model_dump()

    def visit(value: object) -> Iterable[float]:
        if isinstance(value, float):
            yield value
        elif isinstance(value, dict):
            for item in value.values():
                yield from visit(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                yield from visit(item)

    return visit(values)


def _validate_entity_length(entity: DrawingEntity) -> None:
    if isinstance(entity, ContourEntity):
        compile_contour(entity)
    if isinstance(entity, (CircleEntity, ArcEntity, CircularEntity)) and entity.radius == 0:
        raise ValueError("zero-length geometry is not allowed")
    if isinstance(entity, LineEntity) and entity.start == entity.end:
        raise ValueError("zero-length geometry is not allowed")
    if isinstance(entity, (PolylineEntity, LeaderEntity, SplineEntity)):
        points = _entity_points(entity)
        closed = isinstance(entity, PolylineEntity) and entity.closed
        if len(points) < 2 or _has_zero_length_segment(points, closed=closed):
            raise ValueError("zero-length geometry is not allowed")
    if isinstance(entity, HatchEntity):
        if (
            len(entity.boundary) < 3
            or _has_zero_length_segment(entity.boundary, closed=True)
            or _polygon_area(entity.boundary) == 0
        ):
            raise ValueError("zero-length geometry is not allowed")
    if isinstance(entity, ArcEntity) and (entity.end_angle - entity.start_angle) % 360 == 0:
        raise ValueError("zero-length geometry is not allowed")
    if isinstance(entity, DimensionEntity) and entity.start == entity.end:
        raise ValueError("zero-length geometry is not allowed")
    if isinstance(entity, DimensionEntity) and entity.offset == 0:
        raise ValueError("zero-length geometry is not allowed")


def _entity_points(entity: PolylineEntity | LeaderEntity | SplineEntity) -> list[Point2D]:
    if isinstance(entity, PolylineEntity):
        return entity.vertices
    if isinstance(entity, LeaderEntity):
        return entity.vertices
    return entity.control_points


def _polygon_area(points: list[Point2D]) -> float:
    return sum(
        point[0] * following[1] - following[0] * point[1]
        for point, following in zip(points, [*points[1:], points[0]], strict=True)
    ) / 2


def _has_zero_length_segment(points: list[Point2D], *, closed: bool) -> bool:
    pairs = zip(points, points[1:])
    if any(start == end for start, end in pairs):
        return True
    return closed and points[-1] == points[0]


def _emit_entity(modelspace: ezdxf.layouts.Modelspace, entity: DrawingEntity) -> None:
    attributes = {"layer": entity.layer}
    if isinstance(entity, LineEntity):
        modelspace.add_line(entity.start, entity.end, dxfattribs=attributes)
    elif isinstance(entity, PolylineEntity):
        modelspace.add_lwpolyline(entity.vertices, close=entity.closed, dxfattribs=attributes)
    elif isinstance(entity, ContourEntity):
        modelspace.add_lwpolyline(compile_contour(entity), format="xyb", close=True, dxfattribs=attributes)
    elif isinstance(entity, CircleEntity):
        modelspace.add_circle(entity.center, entity.radius, dxfattribs=attributes)
    elif isinstance(entity, ArcEntity):
        modelspace.add_arc(entity.center, entity.radius, entity.start_angle, entity.end_angle, dxfattribs=attributes)
    elif isinstance(entity, CircularEntity):
        # One kind in the spec, native kinds in the file: a full sweep is a
        # real CIRCLE, anything smaller is a real ARC on the same carrier.
        if entity.is_full_circle:
            circle = modelspace.add_circle(entity.center, entity.radius, dxfattribs=attributes)
            if entity.layer == "CENTER" and entity.source_id == "hlr-3d-src":
                # Pitch-circle gaps of 0.25 mm disappear at sheet preview
                # resolution. Keep a single editable circle with 1 mm gaps.
                circle.dxf.ltscale = 4.0
        else:
            # Reduce first: adding a small sweep to a huge direction loses
            # the sweep in floating-point arithmetic.
            start = entity.start_angle % 360.0
            modelspace.add_arc(entity.center, entity.radius, start, (start + entity.sweep) % 360.0, dxfattribs=attributes)
    elif isinstance(entity, SplineEntity):
        modelspace.add_open_spline(
            entity.control_points,
            degree=min(3, len(entity.control_points) - 1),
            dxfattribs=attributes,
        )
    elif isinstance(entity, HatchEntity):
        hatch = modelspace.add_hatch(dxfattribs=attributes)
        hatch.set_pattern_fill(entity.pattern)
        hatch.paths.add_polyline_path(entity.boundary, is_closed=True)
    elif isinstance(entity, TextEntity):
        modelspace.add_text(
            entity.text,
            dxfattribs={**attributes, "height": entity.height, "rotation": entity.rotation, "style": entity.style},
        ).set_placement(entity.insert)
    elif isinstance(entity, MTextEntity):
        mtext = modelspace.add_mtext(entity.text, dxfattribs={**attributes, "char_height": entity.height, "style": entity.style})
        if entity.width is not None:
            mtext.dxf.width = entity.width
        mtext.set_location(entity.insert)
    elif isinstance(entity, LeaderEntity):
        modelspace.add_leader(entity.vertices, dxfattribs=attributes)
    elif isinstance(entity, DimensionEntity):
        dimension = modelspace.add_aligned_dim(
            entity.start,
            entity.end,
            entity.offset,
            text=entity.text or "<>",
            dimstyle="DIM",
            override={"dimclrd": 256, "dimclre": 256, "dimclrt": 256},
            dxfattribs=attributes,
        )
        dimension.render()
    else:  # pragma: no cover - exhaustive union guard
        raise TypeError(f"unsupported entity: {entity!r}")


def _dxf_type(entity: DrawingEntity) -> str:
    if isinstance(entity, CircularEntity):
        return "CIRCLE" if entity.is_full_circle else "ARC"
    return {
        "line": "LINE",
        "polyline": "LWPOLYLINE",
        "contour": "LWPOLYLINE",
        "circle": "CIRCLE",
        "arc": "ARC",
        "spline": "SPLINE",
        "hatch": "HATCH",
        "text": "TEXT",
        "mtext": "MTEXT",
        "leader": "LEADER",
        "dimension": "DIMENSION",
    }[entity.kind]


def _modelspace_bounds(document: ezdxf.document.Drawing) -> Bounds:
    bounds = bbox.extents(document.modelspace())
    if not bounds.has_data:
        raise ValueError("generated DXF has no modelspace bounds")
    return Bounds(
        min_x=float(bounds.extmin.x),
        min_y=float(bounds.extmin.y),
        max_x=float(bounds.extmax.x),
        max_y=float(bounds.extmax.y),
    )
