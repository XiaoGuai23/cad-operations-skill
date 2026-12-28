"""Axial sections of turned cylindrical gears, including the visible half behind the cut."""

from __future__ import annotations

from collections.abc import Mapping
from math import cos, hypot, isfinite, pi, radians, sin, sqrt
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .entities import DrawingEntity, HatchEntity, LineEntity, Point2D, PolylineEntity

if TYPE_CHECKING:
    from ezdxf.entities import DXFGraphic
    from ezdxf.layouts import BaseLayout


class _GearBody(BaseModel):
    """Cylindrical gear in mm. All four recess dimensions must be supplied together.

    The web and hub are centered on the wheel mid-plane. Angle zero is along
    the positive radial direction of the section (+Y in the right-hand end
    view, +X in the lower end view). Positive angles turn counterclockwise.
    """

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)

    face_width: float
    bore_diameter: float
    keyway_width: float | None = None
    keyway_depth: float | None = None
    hub_diameter: float | None = None
    hub_width: float | None = None
    rim_inner_diameter: float | None = None
    web_thickness: float | None = None
    web_hole_count: int = Field(default=0, ge=0, le=4096)
    web_hole_diameter: float | None = None
    web_hole_pcd: float | None = None
    web_hole_angle_deg: float = 0.0

    def diameters(self) -> tuple[float, float, float]:
        """Tip, pitch, root, in the transverse plane."""
        raise NotImplementedError

    @model_validator(mode="after")
    def validate_gear(self) -> _GearBody:
        tip_dia, pitch_dia, root_dia = self.diameters()
        if self.face_width <= 0 or not (isfinite(tip_dia) and tip_dia > pitch_dia > root_dia > self.bore_diameter > 0):
            raise ValueError("require positive face_width and tip_diameter > pitch_diameter > root_diameter > bore_diameter > 0")

        dims = (self.hub_diameter, self.hub_width, self.rim_inner_diameter, self.web_thickness)
        if any(d is not None for d in dims):
            if None in dims:
                raise ValueError("recessed gear requires hub_diameter, hub_width, rim_inner_diameter and web_thickness")
            if not self.bore_diameter < self.hub_diameter < self.rim_inner_diameter < root_dia:
                raise ValueError("require bore_diameter < hub_diameter < rim_inner_diameter < root diameter")
            if not 0 < self.web_thickness < min(self.hub_width, self.face_width):
                raise ValueError("web_thickness must be positive and smaller than hub_width and face_width")
        if self.web_hole_count:
            if self.rim_inner_diameter is None or self.web_hole_diameter is None or self.web_hole_pcd is None:
                raise ValueError("web holes require the recess dimensions, web_hole_diameter and web_hole_pcd")
            pcd, diameter = self.web_hole_pcd, self.web_hole_diameter
            if not 0 < diameter < min(pcd - self.hub_diameter, self.rim_inner_diameter - pcd):
                raise ValueError("web hole interferes with hub or rim")
            if self.web_hole_count > 1 and diameter >= pcd * sin(pi / self.web_hole_count):
                raise ValueError("adjacent web holes overlap")
        elif self.web_hole_diameter is not None or self.web_hole_pcd is not None or self.web_hole_angle_deg:
            raise ValueError("web hole dimensions or orientation require a positive web_hole_count")

        if (self.keyway_width, self.keyway_depth) not in ((None, None), (0, 0)):
            if not self.keyway_width or not self.keyway_depth or not 0 < self.keyway_width < self.bore_diameter:
                raise ValueError("provide keyway_width smaller than the bore and a positive keyway_depth")
            corner_dia = hypot(self.bore_diameter + 2 * self.keyway_depth, self.keyway_width)
            if self.keyway_depth <= 0 or corner_dia >= (self.hub_diameter or root_dia):
                raise ValueError("keyway_depth must be positive and the slot corners must lie inside the hub")
        return self

    def hole_centers(self) -> list[Point2D]:
        """Return end-view coordinates in drawing order; do not round the section to a hole axis."""
        radius = (self.web_hole_pcd or 0) / 2
        phase = radians(self.web_hole_angle_deg % 360)
        result = []
        for i in range(self.web_hole_count):
            angle = phase + i * 2 * pi / self.web_hole_count
            x, y = cos(angle), sin(angle)
            result.append((radius * x if abs(x) > 1e-14 else 0.0, radius * y if abs(y) > 1e-14 else 0.0))
        return result

    @property
    def keyway_start(self) -> float:
        """Radial location of the rear slot/bore intersection projected onto the section."""
        return sqrt((self.bore_diameter / 2) ** 2 - ((self.keyway_width or 0) / 2) ** 2)


class SpurGearParameters(_GearBody):
    """Standard external spur gear. The three diameters follow the supplied module and tooth count."""

    module_mm: float = Field(default=3.0, gt=0)
    teeth: int = Field(default=28, ge=10)
    face_width: float = 28.0
    bore_diameter: float = 24.0

    def diameters(self) -> tuple[float, float, float]:
        m, z = self.module_mm, self.teeth
        return m * (z + 2), m * z, m * (z - 2.5)

    @model_validator(mode="after")
    def validate_spur(self) -> SpurGearParameters:
        if self.bore_diameter >= self.diameters()[2] - 8.0:
            raise ValueError("bore_diameter leaves insufficient rim thickness below gear root diameter")
        return self


class GearSectionParameters(_GearBody):
    """Known transverse diameters, e.g. for a helical or shifted external gear.

    No tooth profile, module, helix angle or tooth count is inferred.
    """

    tip_diameter: float
    pitch_diameter: float
    root_diameter: float

    def diameters(self) -> tuple[float, float, float]:
        return self.tip_diameter, self.pitch_diameter, self.root_diameter


def _cut_openings(params: _GearBody) -> dict[int, tuple[float, float, bool]]:
    """Cut each cylindrical hole by the actual plane. Off-axis cuts expose a chord."""
    openings: dict[int, tuple[float, float, bool]] = {}
    radius = (params.web_hole_diameter or 0) / 2
    for x, depth in params.hole_centers():
        if abs(depth) >= radius * (1 - 1e-12):
            continue  # tangent or entirely outside the plane
        half = sqrt((radius - depth) * (radius + depth))
        openings[1 if x > 0 else -1] = (abs(x) - half, abs(x) + half, depth == 0)
    return openings


def build_gear_section(
    params: SpurGearParameters | GearSectionParameters,
    *,
    origin: Point2D = (0.0, 0.0),
    axis: Literal["horizontal", "vertical"] = "horizontal",
    shaft_span: tuple[float, float] | None = None,
    source_id: str = "gear-section",
) -> list[DrawingEntity]:
    """Build an axial full section around the gear center.

    The axial coordinate is +X for horizontal and +Y for vertical. The
    positive radial side is respectively +Y and +X. For an assembly pass
    the signed start and end of a straight through-shaft relative to origin.
    Its uncut lines are included, ready to meet the next shaft steps.
    """
    if axis not in ("horizontal", "vertical") or len(origin) != 2 or not all(map(isfinite, origin)):
        raise ValueError("finite 2D origin and horizontal or vertical gear axis required")
    half = params.face_width / 2
    hub = (params.hub_width or params.face_width) / 2
    span = max(half, hub)
    if shaft_span is not None and not (
        len(shaft_span) == 2 and all(map(isfinite, shaft_span)) and shaft_span[0] < -span and shaft_span[1] > span
    ):
        raise ValueError("shaft_span must extend beyond both the hub and rim")
    tip, pitch, root = (d / 2 for d in params.diameters())
    bore = params.bore_diameter / 2
    key_depth = params.keyway_depth or 0
    openings = _cut_openings(params)
    result: list[DrawingEntity] = []

    def xy(axial: float, radial: float) -> Point2D:
        dx, dy = (axial, radial) if axis == "horizontal" else (radial, axial)
        return origin[0] + dx, origin[1] + dy

    def line(a: float, r: float, b: float, s: float, layer: str = "OUTLINE") -> None:
        result.append(LineEntity(kind="line", start=xy(a, r), end=xy(b, s), layer=layer, source_id=source_id))

    def cut(side: int, right: list[Point2D]) -> None:
        # From the meridian profile construct only the actual cut material.
        path = [xy(u, side * v) for u, v in right]
        path.extend(xy(-u, side * v) for u, v in reversed(right))
        result.append(PolylineEntity(kind="polyline", vertices=path, closed=True, layer="OUTLINE", source_id=source_id))
        result.append(HatchEntity(kind="hatch", boundary=path, pattern="ANSI31", layer="HATCH", source_id=source_id))

    for side in (-1, 1):
        start = bore + (key_depth if side == 1 else 0)
        if params.web_thickness is not None:
            web = params.web_thickness / 2
            shoulder = params.hub_diameter / 2
            inner = params.rim_inner_diameter / 2
            lower = [(hub, start), (hub, shoulder), (web, shoulder)]
            upper = [(web, inner), (half, inner), (half, root)]
            if side in openings:
                low, high, central = openings[side]
                cut(side, lower + [(web, low)])
                cut(side, [(web, high)] + upper)
                # The rear half of each web hole remains visible between the two cuts.
                for end in (-web, web):
                    line(end, side * low, end, side * high)
                if central:
                    mid = side * (low + high) / 2
                    line(-web - 1.5, mid, web + 1.5, mid, "CENTER")
                    line(0, side * (low - 1.5), 0, side * (high + 1.5), "CENTER")
            else:
                cut(side, lower + upper)

            # Project the inner cylindrical rim behind the recess. A proud
            # or flush hub hides it up to the hub OD. A recessed hub does
            # not reach the rim end plane, leaving the far rim visible.
            for end in (-half, half):
                if hub >= half:
                    line(end, side * shoulder, end, side * inner)
                elif shaft_span is not None:
                    line(end, side * bore, end, side * inner)
                elif side == 1:
                    line(end, -inner, end, inner)
        else:
            cut(side, [(half, start), (half, root)])

        # The teeth are uncut; the solid root boundary is already in cut().
        line(-half, side * tip, half, side * tip)
        for end in (-half, half):
            line(end, side * root, end, side * tip)
        line(-half - 1.8, side * pitch, half + 1.8, side * pitch, "CENTER")

        # In a loose part we see the far semicircular bore mouths. A fitted
        # shaft occludes those edges and shares the bore walls without overlap.
        end = side * hub
        if shaft_span is None:
            line(end, -bore, end, bore + key_depth)
        else:
            line(shaft_span[0], side * bore, -hub, side * bore)
            line(hub, side * bore, shaft_span[1], side * bore)
            if key_depth:
                line(end, bore, end, bore + key_depth)
    if key_depth:
        key_edge = params.keyway_start if shaft_span is None else bore
        line(-hub, key_edge, hub, key_edge)
    lo, hi = shaft_span or (-span, span)
    line(lo - 2, 0, hi + 2, 0, "CENTER")
    return result


def draw_gear_section(
    layout: BaseLayout,
    params: SpurGearParameters | GearSectionParameters,
    *,
    origin: Point2D = (0.0, 0.0),
    axis: Literal["horizontal", "vertical"] = "horizontal",
    shaft_span: tuple[float, float] | None = None,
    layer_map: Mapping[str, str] | None = None,
    hatch_angle: float = 45.0,
    hatch_scale: float = 1.0,
) -> list[DXFGraphic]:
    """Draw one editable gear section in an ezdxf layout, returning native entities.

    Existing layer definitions are preserved. On a new drawing use the
    Chinese mechanical layers. For a custom template provide OUTLINE, HATCH
    and CENTER names in layer_map. The angle is the plotted hatch angle.
    """
    entities = build_gear_section(params, origin=origin, axis=axis, shaft_span=shaft_span)
    return _write_section(layout, entities, layer_map, hatch_angle, hatch_scale)


def _write_section(
    layout: BaseLayout, entities: list[DrawingEntity], layer_map: Mapping[str, str] | None,
    hatch_angle: float, hatch_scale: float,
) -> list[DXFGraphic]:
    """Emit a validated tooth projection and its cut material as native entities."""
    from cad_skill_core.inspection.sheet_integrity import LAYERS, LINETYPES

    if not isfinite(hatch_angle) or not isfinite(hatch_scale) or hatch_scale <= 0:
        raise ValueError("finite hatch angle and positive hatch scale required")
    doc = layout.doc
    if layer_map is None:
        use_roles = "OUTLINE" in doc.layers and "粗实线" not in doc.layers
        layer_map = {k: k if use_roles else v[0] for k, v in LAYERS.items()}
    elif not {"OUTLINE", "HATCH", "CENTER"} <= layer_map.keys():
        raise ValueError("template layer_map requires OUTLINE, HATCH and CENTER")
    for role, (default, color) in LAYERS.items():
        name = layer_map.get(role)
        if not name or name in doc.layers:
            continue
        linetype = LINETYPES[default]
        if linetype not in doc.linetypes:
            pattern = [12, 8, -1.5, 1, -1.5] if role == "CENTER" else [6, 4, -2]
            doc.linetypes.add(linetype, pattern=pattern)
        width = 70 if role in ("OUTLINE", "FRAME") else 35
        doc.layers.add(name, color=color, linetype=linetype, lineweight=width)
    written = []
    for entity in entities:
        attrs = {"layer": layer_map[entity.layer], "color": 256}
        if isinstance(entity, LineEntity):
            written.append(layout.add_line(entity.start, entity.end, dxfattribs=attrs))
        elif isinstance(entity, PolylineEntity):
            written.append(layout.add_lwpolyline(entity.vertices, close=entity.closed, dxfattribs=attrs))
        elif isinstance(entity, HatchEntity):
            hatch = layout.add_hatch(color=256, dxfattribs=attrs)
            hatch.set_pattern_fill("ANSI31", color=256, angle=hatch_angle - 45, scale=hatch_scale)
            hatch.paths.add_polyline_path(entity.boundary, is_closed=True)
            written.append(hatch)
    return written
