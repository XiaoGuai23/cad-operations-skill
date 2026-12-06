"""Validated, provenance-traceable 3D mechanical modeling specification."""

from __future__ import annotations

from math import acos, cos, hypot, isfinite, pi, sin, tan
from typing import Annotated, Literal, TypeAlias

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints, model_validator

Point2D: TypeAlias = Annotated[
    tuple[float, float],
    BeforeValidator(lambda v: tuple(v) if isinstance(v, list) else v),
]

Point3D: TypeAlias = Annotated[
    tuple[float, float, float],
    BeforeValidator(
        lambda v: tuple(float(x) if isinstance(x, int) and not isinstance(x, bool) else x for x in v)
        if isinstance(v, (list, tuple)) and len(v) == 3
        else v
    ),
]

HoleXY: TypeAlias = Annotated[
    tuple[float, float, float],
    BeforeValidator(lambda v: tuple(v) if isinstance(v, list) else v),
]

ShaftStep: TypeAlias = Annotated[
    tuple[float, float],
    BeforeValidator(lambda v: tuple(v) if isinstance(v, list) else v),
]

NonBlankStr = Annotated[str, StringConstraints(pattern=r"\S")]


class Strict3DModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Project3D(Strict3DModel):
    name: NonBlankStr
    drawing_number: str | None = None
    units: Literal["mm"] = "mm"


class SourcedMaterial3D(Strict3DModel):
    text: NonBlankStr
    source_id: NonBlankStr


class Provenance3D(Strict3DModel):
    id: NonBlankStr
    file: str
    locator: str
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)


class ParameterProvenance3D(Strict3DModel):
    name: NonBlankStr
    label_zh: NonBlankStr
    label_en: NonBlankStr
    value: float | int | str
    unit: str = "mm"
    origin: Literal["user_specified", "derived", "system_assumed"]
    affects_mating: bool = False
    formula: str | None = None
    source_id: str | None = None
    source_file: str | None = None
    source_locator: str | None = None


class Validation3D(Strict3DModel):
    missing: list[str] = Field(default_factory=list)
    conflicts: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    readiness: Literal["fit_ready", "schematic_only", "incomplete"] = "fit_ready"
    preflight_message_zh: str | None = None
    preflight_message_en: str | None = None
    unconfirmed_mating_params: list[str] = Field(default_factory=list)
    parameter_provenance: list[ParameterProvenance3D] = Field(default_factory=list)


class Box3D(Strict3DModel):
    """Axis-aligned rectangular block centered on XY origin, Z in [0, height], with optional Z through-holes."""

    kind: Literal["box"]
    width: float
    depth: float
    height: float
    through_holes: list[HoleXY] = Field(default_factory=list)
    source_id: NonBlankStr

    @model_validator(mode="after")
    def validate_box(self) -> Box3D:
        if not all(isfinite(v) for v in (self.width, self.depth, self.height)):
            raise ValueError("box dimensions must be finite")
        if self.width <= 0 or self.depth <= 0 or self.height <= 0:
            raise ValueError("box width, depth, and height must be positive")
        half_w, half_d = self.width / 2.0, self.depth / 2.0
        for idx, (hx, hy, hd) in enumerate(self.through_holes):
            if not all(isfinite(v) for v in (hx, hy, hd)) or hd <= 0:
                raise ValueError(f"through_hole {idx} must have finite coordinates and positive diameter")
            r = hd / 2.0
            if abs(hx) + r >= half_w - 0.5 or abs(hy) + r >= half_d - 0.5:
                raise ValueError(f"through_hole {idx} breaks through outer box wall")
            for prev_x, prev_y, prev_d in self.through_holes[:idx]:
                if hypot(hx - prev_x, hy - prev_y) <= (hd + prev_d) / 2.0 + 0.5:
                    raise ValueError("box through_holes overlap each other")
        return self


class Cylinder3D(Strict3DModel):
    """Coaxial solid or hollow cylinder along Z in [0, height]."""

    kind: Literal["cylinder"]
    outer_diameter: float
    bore_diameter: float = 0.0
    height: float
    source_id: NonBlankStr

    @model_validator(mode="after")
    def validate_cylinder(self) -> Cylinder3D:
        if not all(isfinite(v) for v in (self.outer_diameter, self.bore_diameter, self.height)):
            raise ValueError("cylinder dimensions must be finite")
        if self.outer_diameter <= 0 or self.height <= 0:
            raise ValueError("cylinder outer_diameter and height must be positive")
        if self.bore_diameter < 0 or self.bore_diameter >= self.outer_diameter:
            raise ValueError("cylinder bore_diameter must satisfy 0 <= bore_diameter < outer_diameter")
        return self


class ExtrudePolygon3D(Strict3DModel):
    """2.5D linear extrusion along Z in [0, height] from a simple outer polygon and disjoint inner loops."""

    kind: Literal["extrude_polygon"]
    outer_loop: list[Point2D] = Field(min_length=3)
    inner_loops: list[list[Point2D]] = Field(default_factory=list)
    height: float
    source_id: NonBlankStr

    @model_validator(mode="after")
    def validate_extrude(self) -> ExtrudePolygon3D:
        if not isfinite(self.height) or self.height <= 0:
            raise ValueError("extrude height must be positive and finite")
        for pt in self.outer_loop:
            if not (isfinite(pt[0]) and isfinite(pt[1])):
                raise ValueError("outer_loop coordinates must be finite")
        for loop in self.inner_loops:
            if len(loop) < 3:
                raise ValueError("each inner_loop requires at least 3 vertices")
            for pt in loop:
                if not (isfinite(pt[0]) and isfinite(pt[1])):
                    raise ValueError("inner_loop coordinates must be finite")
        return self


class Flange3D(Strict3DModel):
    """3D circular flange with optional raised neck/hub, central bore, and bolt-circle through-holes."""

    kind: Literal["flange_3d"]
    outer_diameter: float
    bore_diameter: float = 0.0
    thickness: float = 20.0
    hub_diameter: float | None = None
    hub_height: float = 0.0
    bolt_circle_diameter: float | None = None
    hole_diameter: float | None = None
    hole_count: int = 0
    source_id: NonBlankStr

    @model_validator(mode="after")
    def validate_flange(self) -> Flange3D:
        nums = [self.outer_diameter, self.bore_diameter, self.thickness, self.hub_height]
        for opt in (self.hub_diameter, self.bolt_circle_diameter, self.hole_diameter):
            if opt is not None:
                nums.append(opt)
        if not all(isfinite(v) for v in nums):
            raise ValueError("flange_3d parameters must be finite")
        if self.outer_diameter <= 0 or self.thickness <= 0:
            raise ValueError("flange_3d outer_diameter and thickness must be positive")
        if self.bore_diameter < 0 or self.bore_diameter >= self.outer_diameter:
            raise ValueError("flange_3d bore_diameter must satisfy 0 <= bore_diameter < outer_diameter")
        if self.hub_height < 0:
            raise ValueError("flange_3d hub_height cannot be negative")
        if self.hub_height > 0:
            if self.hub_diameter is None:
                raise ValueError("hub_diameter is required when hub_height > 0")
            if not (self.bore_diameter + 2.0 <= self.hub_diameter <= self.outer_diameter - 4.0):
                raise ValueError("hub_diameter must lie strictly between bore_diameter and outer_diameter")
        if self.hole_count < 0:
            raise ValueError("hole_count cannot be negative")
        if self.hole_count > 0:
            if self.bolt_circle_diameter is None or self.hole_diameter is None or self.hole_diameter <= 0:
                raise ValueError("bolt_circle_diameter and positive hole_diameter are required when hole_count > 0")
            inner_limit = max(self.bore_diameter, self.hub_diameter or 0.0)
            if not (inner_limit + self.hole_diameter + 2.0 <= self.bolt_circle_diameter <= self.outer_diameter - self.hole_diameter - 2.0):
                raise ValueError("bolt holes interfere with bore/hub or outer flange rim")
            if self.hole_count >= 2 and self.bolt_circle_diameter * sin(pi / self.hole_count) <= self.hole_diameter * 1.1:
                raise ValueError("adjacent bolt holes overlap on bolt circle")
        return self


class SteppedShaft3D(Strict3DModel):
    """Coaxial multi-stepped cylindrical shaft along Z in [0, sum(lengths)], with optional axial bore."""

    kind: Literal["stepped_shaft_3d"]
    steps: list[ShaftStep] = Field(min_length=1)
    bore_diameter: float = 0.0
    source_id: NonBlankStr

    @model_validator(mode="after")
    def validate_shaft(self) -> SteppedShaft3D:
        if not isfinite(self.bore_diameter) or self.bore_diameter < 0:
            raise ValueError("bore_diameter must be non-negative and finite")
        for idx, (length, dia) in enumerate(self.steps, start=1):
            if not (isfinite(length) and isfinite(dia)) or length <= 0 or dia <= 0:
                raise ValueError(f"step {idx} length and diameter must be positive finite numbers")
            if self.bore_diameter > 0 and self.bore_diameter >= dia - 1.0:
                raise ValueError(f"bore_diameter exceeds or leaves insufficient wall on step {idx}")
        return self


class SlottedBracket3D(Strict3DModel):
    """3D rounded rectangular plate with central obround through-slot and optional 4 mounting holes."""

    kind: Literal["slotted_bracket_3d"]
    width: float
    height: float
    thickness: float = 12.0
    corner_radius: float = 8.0
    slot_length: float = 40.0
    slot_width: float = 14.0
    hole_diameter: float | None = None
    hole_inset: float = 16.0
    source_id: NonBlankStr

    @model_validator(mode="after")
    def validate_bracket(self) -> SlottedBracket3D:
        vals = [
            self.width,
            self.height,
            self.thickness,
            self.corner_radius,
            self.slot_length,
            self.slot_width,
            self.hole_inset,
        ]
        if self.hole_diameter is not None:
            vals.append(self.hole_diameter)
        if not all(isfinite(v) for v in vals):
            raise ValueError("slotted_bracket_3d dimensions must be finite")
        if self.width <= 0 or self.height <= 0 or self.thickness <= 0:
            raise ValueError("width, height, and thickness must be positive")
        if not (0 < self.corner_radius < min(self.width, self.height) / 2.0):
            raise ValueError("corner_radius must satisfy 0 < corner_radius < min(width, height)/2")
        if self.slot_width <= 0 or self.slot_length <= self.slot_width:
            raise ValueError("slot requires slot_length > slot_width > 0")
        if self.slot_length >= self.width - 8.0 or self.slot_width >= self.height - 8.0:
            raise ValueError("slot leaves insufficient wall thickness inside plate")
        if self.hole_diameter is not None:
            if self.hole_diameter <= 0:
                raise ValueError("hole_diameter must be positive")
            r = self.hole_diameter / 2.0
            hx = self.width / 2.0 - self.hole_inset
            hy = self.height / 2.0 - self.hole_inset
            if hx - r <= 2.0 or hy - r <= 2.0 or self.hole_inset <= r + 2.0:
                raise ValueError("hole_inset places mounting holes outside valid plate margin")
            # Ensure mounting holes do not intersect central slot
            if hx - r <= self.slot_length / 2.0 + 1.0 and hy - r <= self.slot_width / 2.0 + 1.0:
                raise ValueError("mounting holes interfere with central slot")
        return self


class CylinderBoss3D(Strict3DModel):
    """Additive cylindrical boss rising from the top face of a CompoundSolid3D base."""

    kind: Literal["cylinder_boss"] = "cylinder_boss"
    x: float = 0.0
    y: float = 0.0
    diameter: float
    height: float
    bore_diameter: float = 0.0


class BoxBoss3D(Strict3DModel):
    """Additive rectangular boss rising from the top face of a CompoundSolid3D base."""

    kind: Literal["box_boss"] = "box_boss"
    x: float = 0.0
    y: float = 0.0
    width: float
    depth: float
    height: float


class CounterboreHole3D(Strict3DModel):
    """Subtractive counterbored hole from top face (cbore_diameter x cbore_depth) + through shaft."""

    x: float
    y: float
    through_diameter: float
    cbore_diameter: float
    cbore_depth: float


BossFeature3D: TypeAlias = Annotated[
    CylinderBoss3D | BoxBoss3D,
    Field(discriminator="kind"),
]


class CompoundSolid3D(Strict3DModel):
    """Multi-feature CSG-like solid: box/cylinder base + multiple bosses + through-holes + counterbores."""

    kind: Literal["compound_3d"]
    base_shape: Literal["box", "cylinder"] = "box"
    width: float = 120.0
    depth: float = 80.0
    outer_diameter: float = 120.0
    base_height: float = 16.0
    corner_radius: float = 0.0
    bosses: list[BossFeature3D] = Field(default_factory=list)
    through_holes: list[HoleXY] = Field(default_factory=list)
    counterbores: list[CounterboreHole3D] = Field(default_factory=list)
    source_id: NonBlankStr

    @model_validator(mode="after")
    def validate_compound(self) -> CompoundSolid3D:
        if not isfinite(self.base_height) or self.base_height <= 0:
            raise ValueError("compound_3d base_height must be positive and finite")
        if self.base_shape == "box":
            if not all(isfinite(v) for v in (self.width, self.depth, self.corner_radius)):
                raise ValueError("compound_3d box dimensions must be finite")
            if self.width <= 0 or self.depth <= 0:
                raise ValueError("compound_3d box width and depth must be positive")
            if self.corner_radius < 0 or self.corner_radius >= min(self.width, self.depth) / 2.0:
                raise ValueError("compound_3d corner_radius must satisfy 0 <= r < min(width, depth)/2")
        else:
            if not isfinite(self.outer_diameter) or self.outer_diameter <= 0:
                raise ValueError("compound_3d cylinder outer_diameter must be positive")

        def _within_base(
            cx: float,
            cy: float,
            rx: float,
            ry: float,
            label: str,
            *,
            is_circle: bool = True,
        ) -> None:
            margin = 1.0
            if self.base_shape == "box":
                hw, hd = self.width / 2.0, self.depth / 2.0
                if abs(cx) + rx >= hw - margin or abs(cy) + ry >= hd - margin:
                    raise ValueError(f"{label} exceeds base plate boundary")
                cr = self.corner_radius
                if cr > 0.0:
                    ax_c = hw - cr
                    ay_c = hd - cr
                    acx, acy = abs(cx), abs(cy)
                    if is_circle:
                        if acx >= ax_c and acy >= ay_c:
                            if hypot(acx - ax_c, acy - ay_c) + rx >= cr - margin:
                                raise ValueError(f"{label} breaks rounded corner_radius boundary")
                        elif acx + rx > ax_c and acy + rx > ay_c:
                            for k_ang in range(33):
                                ang = 0.5 * pi * k_ang / 32.0
                                px = acx + rx * cos(ang)
                                py = acy + rx * sin(ang)
                                if px > ax_c and py > ay_c and hypot(px - ax_c, py - ay_c) >= cr - margin:
                                    raise ValueError(f"{label} breaks rounded corner_radius boundary")
                    else:
                        px = acx + rx
                        py = acy + ry
                        if px > ax_c and py > ay_c and hypot(px - ax_c, py - ay_c) >= cr - margin:
                            raise ValueError(f"{label} breaks rounded corner_radius boundary")
            else:
                r_base = self.outer_diameter / 2.0
                if is_circle:
                    if hypot(cx, cy) + rx >= r_base - margin:
                        raise ValueError(f"{label} exceeds cylindrical base boundary")
                else:
                    if hypot(abs(cx) + rx, abs(cy) + ry) >= r_base - margin:
                        raise ValueError(f"{label} exceeds cylindrical base boundary")

        # Collect top/bottom-face exact 2D footprints `("circle"|"rect", cx, cy, rx, ry, label)` to guarantee disjoint manifold stitching
        top_footprints: list[tuple[str, float, float, float, float, str]] = []
        bot_footprints: list[tuple[str, float, float, float, float, str]] = []

        for idx, boss in enumerate(self.bosses):
            if isinstance(boss, CylinderBoss3D):
                if not all(isfinite(v) for v in (boss.x, boss.y, boss.diameter, boss.height, boss.bore_diameter)):
                    raise ValueError(f"boss {idx} parameters must be finite")
                if boss.diameter <= 0 or boss.height <= 0:
                    raise ValueError(f"boss {idx} diameter and height must be positive")
                if boss.bore_diameter < 0 or (boss.bore_diameter > 0 and boss.bore_diameter >= boss.diameter - 1.5):
                    raise ValueError(f"boss {idx} bore_diameter invalid")
                rb = boss.diameter / 2.0
                _within_base(boss.x, boss.y, rb, rb, f"cylinder_boss {idx}", is_circle=True)
                top_footprints.append(("circle", boss.x, boss.y, rb, rb, f"boss[{idx}]"))
                if boss.bore_diameter > 0:
                    r_bore_b = boss.bore_diameter / 2.0
                    bot_footprints.append(("circle", boss.x, boss.y, r_bore_b, r_bore_b, f"boss_bore[{idx}]"))
            else:
                if not all(isfinite(v) for v in (boss.x, boss.y, boss.width, boss.depth, boss.height)):
                    raise ValueError(f"box_boss {idx} parameters must be finite")
                if boss.width <= 0 or boss.depth <= 0 or boss.height <= 0:
                    raise ValueError(f"box_boss {idx} dimensions must be positive")
                hw_b, hd_b = boss.width / 2.0, boss.depth / 2.0
                _within_base(boss.x, boss.y, hw_b, hd_b, f"box_boss {idx}", is_circle=False)
                top_footprints.append(("rect", boss.x, boss.y, hw_b, hd_b, f"box_boss[{idx}]"))

        for idx, (hx, hy, hd) in enumerate(self.through_holes):
            if not all(isfinite(v) for v in (hx, hy, hd)) or hd <= 0:
                raise ValueError(f"through_hole {idx} must be positive and finite")
            rh = hd / 2.0
            _within_base(hx, hy, rh, rh, f"through_hole {idx}")
            top_footprints.append(("circle", hx, hy, rh, rh, f"through_hole[{idx}]"))
            bot_footprints.append(("circle", hx, hy, rh, rh, f"through_hole[{idx}]"))

        for idx, cb in enumerate(self.counterbores):
            if not all(isfinite(v) for v in (cb.x, cb.y, cb.through_diameter, cb.cbore_diameter, cb.cbore_depth)):
                raise ValueError(f"counterbore {idx} parameters must be finite")
            if cb.through_diameter <= 0 or cb.cbore_diameter <= cb.through_diameter + 1.0:
                raise ValueError(f"counterbore {idx} requires cbore_diameter > through_diameter + 1.0")
            if not (0 < cb.cbore_depth < self.base_height - 1.0):
                raise ValueError(f"counterbore {idx} cbore_depth must lie strictly inside base_height")
            rcb = cb.cbore_diameter / 2.0
            rth = cb.through_diameter / 2.0
            _within_base(cb.x, cb.y, rcb, rcb, f"counterbore {idx}")
            top_footprints.append(("circle", cb.x, cb.y, rcb, rcb, f"counterbore[{idx}]"))
            bot_footprints.append(("circle", cb.x, cb.y, rth, rth, f"counterbore[{idx}]"))

        def _footprint_clearance(
            a: tuple[str, float, float, float, float, str],
            b: tuple[str, float, float, float, float, str],
        ) -> float:
            ka, xa, ya, rxa, rya, _ = a
            kb, xb, yb, rxb, ryb, _ = b
            if ka == "circle" and kb == "circle":
                return hypot(xa - xb, ya - yb) - (rxa + rxb)
            if ka == "rect" and kb == "rect":
                dx_sep = abs(xa - xb) - (rxa + rxb)
                dy_sep = abs(ya - yb) - (rya + ryb)
                if dx_sep <= 0.0 and dy_sep <= 0.0:
                    return max(dx_sep, dy_sep)
                return hypot(max(0.0, dx_sep), max(0.0, dy_sep))
            if ka == "rect":
                rx_c, ry_c, hw_r, hd_r, cx_c, cy_c, r_c = xa, ya, rxa, rya, xb, yb, rxb
            else:
                rx_c, ry_c, hw_r, hd_r, cx_c, cy_c, r_c = xb, yb, rxb, ryb, xa, ya, rxa
            dx_o = abs(cx_c - rx_c) - hw_r
            dy_o = abs(cy_c - ry_c) - hd_r
            if dx_o <= 0.0 and dy_o <= 0.0:
                return max(dx_o, dy_o) - r_c
            return hypot(max(0.0, dx_o), max(0.0, dy_o)) - r_c

        for group in (top_footprints, bot_footprints):
            for i in range(len(group)):
                n1 = group[i][5]
                for j in range(i + 1, len(group)):
                    n2 = group[j][5]
                    if _footprint_clearance(group[i], group[j]) <= 0.8:
                        raise ValueError(f"compound_3d features {n1} and {n2} overlap on base face")
        return self


class SpurGear3D(Strict3DModel):
    """3D external spur gear solid with involute-profile teeth, central bore, and flat keyway."""

    kind: Literal["spur_gear_3d"]
    module_mm: float = 3.0
    teeth: int = 24
    face_width: float = 28.0
    bore_diameter: float = 20.0
    keyway_width: float | None = None
    keyway_depth: float | None = None
    source_id: NonBlankStr

    @model_validator(mode="after")
    def validate_gear(self) -> SpurGear3D:
        if not all(isfinite(v) for v in (self.module_mm, self.face_width, self.bore_diameter)):
            raise ValueError("spur_gear_3d parameters must be finite")
        if self.module_mm <= 0 or self.face_width <= 0 or self.teeth < 8:
            raise ValueError("spur_gear_3d requires module_mm > 0, face_width > 0, and teeth >= 8")
        root_d = self.module_mm * (self.teeth - 2.5)
        if self.bore_diameter < 0 or self.bore_diameter >= root_d - 4.0:
            raise ValueError("spur_gear_3d bore_diameter exceeds safe root cylinder wall")
        return self


class BearingCap3D(Strict3DModel):
    """3D stepped reducer bearing end-cap with spigot, stepped internal chamber, and bolt holes."""

    kind: Literal["bearing_cap_3d"]
    flange_diameter: float = 130.0
    spigot_diameter: float = 90.0
    bore_diameter: float = 42.0
    total_height: float = 32.0
    flange_thickness: float = 12.0
    bolt_circle_diameter: float = 110.0
    hole_diameter: float = 9.0
    hole_count: int = 6
    source_id: NonBlankStr

    @model_validator(mode="after")
    def validate_cap(self) -> BearingCap3D:
        vals = [
            self.flange_diameter,
            self.spigot_diameter,
            self.bore_diameter,
            self.total_height,
            self.flange_thickness,
            self.bolt_circle_diameter,
            self.hole_diameter,
        ]
        if not all(isfinite(v) for v in vals):
            raise ValueError("bearing_cap_3d parameters must be finite")
        if not (0 < self.bore_diameter + 8.0 < self.spigot_diameter < self.flange_diameter - 10.0):
            raise ValueError("bearing_cap_3d diameters must satisfy bore < spigot < flange")
        if not (4.0 <= self.flange_thickness <= self.total_height - 6.0):
            raise ValueError("bearing_cap_3d flange_thickness must lie within total_height")
        if self.hole_count > 0:
            if not (self.spigot_diameter + self.hole_diameter + 2.0 <= self.bolt_circle_diameter <= self.flange_diameter - self.hole_diameter - 2.0):
                raise ValueError("bearing_cap_3d bolt circle interferes with spigot or outer flange rim")
        return self


class RibbedBracket3D(Strict3DModel):
    """3D L-shaped right-angle bracket with central triangular stiffening rib, boss hole, and base holes."""

    kind: Literal["ribbed_bracket_3d"]
    base_length: float = 130.0
    base_width: float = 84.0
    total_height: float = 92.0
    base_thickness: float = 14.0
    wall_thickness: float = 14.0
    rib_thickness: float = 10.0
    boss_hole_diameter: float = 28.0
    mount_hole_diameter: float = 12.0
    source_id: NonBlankStr

    @model_validator(mode="after")
    def validate_ribbed(self) -> RibbedBracket3D:
        vals = [
            self.base_length,
            self.base_width,
            self.total_height,
            self.base_thickness,
            self.wall_thickness,
            self.rib_thickness,
            self.boss_hole_diameter,
            self.mount_hole_diameter,
        ]
        if not all(isfinite(v) for v in vals):
            raise ValueError("ribbed_bracket_3d parameters must be finite")
        if self.base_length <= self.wall_thickness + 30.0 or self.total_height <= self.base_thickness + 30.0:
            raise ValueError("ribbed_bracket_3d base_length or total_height too small")
        if not (2.0 <= self.rib_thickness <= self.base_width - 24.0):
            raise ValueError("ribbed_bracket_3d rib_thickness leaves insufficient margin for base holes")
        if self.boss_hole_diameter <= 0 or self.boss_hole_diameter >= self.base_width - 12.0:
            raise ValueError("ribbed_bracket_3d boss_hole_diameter invalid")
        return self


class LoftSection3D(Strict3DModel):
    """Planar cross-section station for a multi-section 3D loft."""

    z: float
    shape: Literal["circle", "rect", "polygon"] = "circle"
    diameter: float | None = None
    width: float | None = None
    depth: float | None = None
    corner_radius: float = 0.0
    vertices: list[Point2D] = Field(default_factory=list)
    offset_x: float = 0.0
    offset_y: float = 0.0
    twist_deg: float = 0.0

    @model_validator(mode="after")
    def validate_section(self) -> LoftSection3D:
        if not all(isfinite(v) for v in (self.z, self.corner_radius, self.offset_x, self.offset_y, self.twist_deg)):
            raise ValueError("loft section numeric fields must be finite")
        if self.shape == "circle":
            if self.diameter is None or not isfinite(self.diameter) or self.diameter <= 0:
                raise ValueError("circle loft section requires positive diameter")
        elif self.shape == "rect":
            if (
                self.width is None
                or self.depth is None
                or not (isfinite(self.width) and isfinite(self.depth))
                or self.width <= 0
                or self.depth <= 0
            ):
                raise ValueError("rect loft section requires positive width and depth")
            if self.corner_radius < 0 or self.corner_radius * 2.0 >= min(self.width, self.depth):
                raise ValueError("rect loft section corner_radius out of range")
        else:
            if len(self.vertices) < 3:
                raise ValueError("polygon loft section requires at least 3 vertices")
            for pt in self.vertices:
                if not (isfinite(pt[0]) and isfinite(pt[1])):
                    raise ValueError("polygon loft section vertices must be finite")
        return self


class Loft3D(Strict3DModel):
    """Multi-section spatial loft solid (e.g. circle-to-rectangle transition nozzle or tapered duct)."""

    kind: Literal["loft_3d"]
    sections: list[LoftSection3D] = Field(min_length=2)
    wall_thickness: float = 0.0
    slices_per_span: int = 16
    source_id: NonBlankStr

    @model_validator(mode="after")
    def validate_loft(self) -> Loft3D:
        zs = [s.z for s in self.sections]
        if any(zs[i + 1] <= zs[i] + 1e-3 for i in range(len(zs) - 1)):
            raise ValueError("loft_3d sections must have strictly increasing z elevations")
        if not isfinite(self.wall_thickness) or self.wall_thickness < 0:
            raise ValueError("loft_3d wall_thickness must be >= 0")
        if self.slices_per_span < 2 or self.slices_per_span > 128:
            raise ValueError("loft_3d slices_per_span must be in [2, 128]")
        if self.wall_thickness > 0.0:
            for idx, sec in enumerate(self.sections):
                if sec.shape == "circle":
                    inscribed_half = 0.5 * float(sec.diameter or 0.0)
                elif sec.shape == "rect":
                    inscribed_half = 0.5 * min(float(sec.width or 0.0), float(sec.depth or 0.0))
                else:
                    pts = sec.vertices
                    n_v = len(pts)
                    xs = [p[0] for p in pts]
                    ys = [p[1] for p in pts]
                    area = abs(
                        0.5
                        * sum(
                            pts[i][0] * pts[(i + 1) % n_v][1] - pts[(i + 1) % n_v][0] * pts[i][1]
                            for i in range(n_v)
                        )
                    )
                    perim = sum(
                        hypot(pts[(i + 1) % n_v][0] - pts[i][0], pts[(i + 1) % n_v][1] - pts[i][1])
                        for i in range(n_v)
                    )
                    if area <= 1e-6 or perim <= 1e-6:
                        raise ValueError(f"loft_3d polygon section {idx} has degenerate area")
                    inscribed_half = min(
                        0.5 * (max(xs) - min(xs)),
                        0.5 * (max(ys) - min(ys)),
                        2.0 * area / perim,
                    )
                if self.wall_thickness >= inscribed_half - 0.5:
                    raise ValueError(
                        f"loft_3d wall_thickness ({self.wall_thickness:g}) exceeds inscribed half-width "
                        f"({inscribed_half:g}) of section {idx}"
                    )
        return self


class Sweep3D(Strict3DModel):
    """Spatial 3D swept solid or hollow pipe along a 3D path with optional bend fillet radius."""

    kind: Literal["sweep_3d"]
    profile_shape: Literal["circle", "rect"] = "circle"
    outer_diameter: float | None = 32.0
    bore_diameter: float = 0.0
    width: float | None = None
    height: float | None = None
    path_points: list[Point3D] = Field(min_length=2)
    bend_radius: float = 0.0
    source_id: NonBlankStr

    @model_validator(mode="after")
    def validate_sweep(self) -> Sweep3D:
        if not isfinite(self.bend_radius) or self.bend_radius < 0:
            raise ValueError("sweep_3d bend_radius must be >= 0")
        if self.profile_shape == "circle":
            if self.outer_diameter is None or self.outer_diameter <= 0:
                raise ValueError("circle sweep_3d requires positive outer_diameter")
            if self.bore_diameter < 0 or (self.bore_diameter > 0 and self.bore_diameter >= self.outer_diameter - 1.0):
                raise ValueError("circle sweep_3d bore_diameter must leave >= 0.5 mm wall")
            r_outer = float(self.outer_diameter) / 2.0
        else:
            if self.width is None or self.height is None or self.width <= 0 or self.height <= 0:
                raise ValueError("rect sweep_3d requires positive width and height")
            r_outer = max(float(self.width), float(self.height)) / 2.0

        seg_vecs: list[tuple[float, float, float]] = []
        seg_lens: list[float] = []
        for p0, p1 in zip(self.path_points, self.path_points[1:]):
            dx, dy, dz = p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2]
            seg_len = (dx * dx + dy * dy + dz * dz) ** 0.5
            if not isfinite(seg_len) or seg_len < 1.0:
                raise ValueError("sweep_3d consecutive path_points must be >= 1.0 mm apart")
            seg_vecs.append((dx / seg_len, dy / seg_len, dz / seg_len))
            seg_lens.append(seg_len)

        for idx_v in range(1, len(self.path_points) - 1):
            u_in = seg_vecs[idx_v - 1]
            u_out = seg_vecs[idx_v]
            cos_turn = max(-1.0, min(1.0, u_in[0] * u_out[0] + u_in[1] * u_out[1] + u_in[2] * u_out[2]))
            turn_ang = acos(cos_turn)
            if turn_ang <= 1e-3:
                continue
            if self.bend_radius < r_outer - 1e-6:
                raise ValueError(
                    f"sweep_3d bend_radius ({self.bend_radius:g} mm) must be >= profile outer radius "
                    f"({r_outer:g} mm) at bend vertex {idx_v} to prevent inner fold self-intersection"
                )
            if cos_turn > -1.0 + 1e-4:
                half_ang = 0.5 * (pi - turn_ang)
                r_eff = min(self.bend_radius, 0.42 * min(seg_lens[idx_v - 1], seg_lens[idx_v]) * tan(half_ang))
                if r_eff < r_outer - 1e-6:
                    raise ValueError(
                        f"sweep_3d effective bend_radius ({r_eff:.3f} mm) clamped by short path leg is < "
                        f"profile outer radius ({r_outer:g} mm) at bend vertex {idx_v}, causing inner self-intersection"
                    )
        return self


class ShellSolid3D(Strict3DModel):
    """Thin-walled shelled enclosure with outer corner fillets, floor fillet, and optional base through-holes."""

    kind: Literal["shell_3d"]
    outer_width: float = 120.0
    outer_depth: float = 80.0
    outer_height: float = 50.0
    wall_thickness: float = 4.0
    floor_thickness: float | None = None
    corner_radius: float = 8.0
    bottom_fillet_radius: float = 3.0
    open_face: Literal["top", "bottom", "none"] = "top"
    floor_holes: list[HoleXY] = Field(default_factory=list)
    source_id: NonBlankStr

    @model_validator(mode="after")
    def validate_shell(self) -> ShellSolid3D:
        ft = self.floor_thickness if self.floor_thickness is not None else self.wall_thickness
        nums = (
            self.outer_width,
            self.outer_depth,
            self.outer_height,
            self.wall_thickness,
            ft,
            self.corner_radius,
            self.bottom_fillet_radius,
        )
        if not all(isfinite(v) for v in nums):
            raise ValueError("shell_3d dimensions must be finite")
        if self.outer_width <= 0 or self.outer_depth <= 0 or self.outer_height <= 0:
            raise ValueError("shell_3d outer dimensions must be positive")
        if self.wall_thickness <= 0 or ft <= 0:
            raise ValueError("shell_3d wall_thickness and floor_thickness must be positive")
        if min(self.outer_width, self.outer_depth) <= 2.0 * self.wall_thickness + 6.0:
            raise ValueError("shell_3d wall_thickness too large for outer_width/outer_depth")
        if self.outer_height <= ft * (2.0 if self.open_face == "none" else 1.0) + 4.0:
            raise ValueError("shell_3d outer_height too small for floor_thickness")
        if self.corner_radius < 0 or self.corner_radius * 2.0 >= min(self.outer_width, self.outer_depth):
            raise ValueError("shell_3d corner_radius out of range")
        if self.bottom_fillet_radius < 0 or self.bottom_fillet_radius >= min(ft, self.outer_height * 0.4):
            raise ValueError("shell_3d bottom_fillet_radius out of range")

        def _rounded_rect_clearance(px: float, py: float, hw: float, hd: float, r_c: float) -> float:
            ax, ay = abs(px), abs(py)
            cx = max(0.0, hw - r_c)
            cy = max(0.0, hd - r_c)
            if ax > cx and ay > cy:
                return r_c - hypot(ax - cx, ay - cy)
            return min(hw - ax, hd - ay)

        in_hw = 0.5 * self.outer_width - self.wall_thickness
        in_hd = 0.5 * self.outer_depth - self.wall_thickness
        in_cr = max(0.0, self.corner_radius - self.wall_thickness)
        bf_hw = 0.5 * self.outer_width - self.bottom_fillet_radius
        bf_hd = 0.5 * self.outer_depth - self.bottom_fillet_radius
        bf_cr = max(0.0, self.corner_radius - self.bottom_fillet_radius)

        for idx, (hx, hy, hdia) in enumerate(self.floor_holes):
            if not all(isfinite(v) for v in (hx, hy, hdia)) or hdia <= 0:
                raise ValueError(f"shell_3d floor_hole {idx} must have finite coordinates and positive diameter")
            r_h = 0.5 * hdia
            clr_in = _rounded_rect_clearance(hx, hy, in_hw, in_hd, in_cr)
            clr_bf = _rounded_rect_clearance(hx, hy, bf_hw, bf_hd, bf_cr)
            if min(clr_in, clr_bf) < r_h + 0.5:
                raise ValueError(f"shell_3d floor_hole {idx} lies outside valid floor bounds")
            for prev_x, prev_y, prev_d in self.floor_holes[:idx]:
                if hypot(hx - prev_x, hy - prev_y) <= 0.5 * (hdia + prev_d) + 0.5:
                    raise ValueError("shell_3d floor_holes overlap each other")
        return self


class CSGPrimitive3D(Strict3DModel):
    """Analytic 3D primitive operand for CSG boolean & fillet-blend trees."""

    shape: Literal["box", "cylinder", "sphere"] = "cylinder"
    mode: Literal["add", "subtract", "intersect"] = "add"
    center: Point3D = (0.0, 0.0, 0.0)
    axis: Literal["x", "y", "z"] = "z"
    width: float = 40.0
    depth: float = 40.0
    height: float = 60.0
    diameter: float = 40.0

    @model_validator(mode="after")
    def validate_prim(self) -> CSGPrimitive3D:
        if not all(isfinite(c) for c in self.center):
            raise ValueError("CSGPrimitive3D center must be finite")
        if self.shape == "box" and min(self.width, self.depth, self.height) <= 0:
            raise ValueError("box CSGPrimitive3D dimensions must be positive")
        if self.shape == "cylinder" and (self.diameter <= 0 or self.height <= 0):
            raise ValueError("cylinder CSGPrimitive3D diameter and height must be positive")
        if self.shape == "sphere" and self.diameter <= 0:
            raise ValueError("sphere CSGPrimitive3D diameter must be positive")
        return self


class BooleanCSG3D(Strict3DModel):
    """General 3D CSG boolean solid with optional smooth intersection-curve fillet blend."""

    kind: Literal["boolean_csg_3d"]
    primitives: list[CSGPrimitive3D] = Field(min_length=2)
    fillet_radius: float = 0.0
    grid_resolution: int = 44
    source_id: NonBlankStr

    @model_validator(mode="after")
    def validate_csg(self) -> BooleanCSG3D:
        if self.primitives[0].mode != "add":
            raise ValueError("first CSG primitive must have mode='add'")
        if not isfinite(self.fillet_radius) or self.fillet_radius < 0:
            raise ValueError("boolean_csg_3d fillet_radius must be >= 0")
        if not (16 <= self.grid_resolution <= 96):
            raise ValueError("boolean_csg_3d grid_resolution must be in [16, 96]")
        return self


Body3D: TypeAlias = Annotated[
    Box3D
    | Cylinder3D
    | ExtrudePolygon3D
    | Flange3D
    | SteppedShaft3D
    | SlottedBracket3D
    | CompoundSolid3D
    | SpurGear3D
    | BearingCap3D
    | RibbedBracket3D
    | Loft3D
    | Sweep3D
    | ShellSolid3D
    | BooleanCSG3D,
    Field(discriminator="kind"),
]


class Model3DSpec(Strict3DModel):
    """Complete, traceable 3D mechanical model specification."""

    schema_version: Literal["1.0"] = "1.0"
    project: Project3D
    material: SourcedMaterial3D | None = None
    technical_notes: list[SourcedMaterial3D] = Field(default_factory=list)
    body: Body3D
    provenance: list[Provenance3D] = Field(min_length=1)
    validation: Validation3D = Field(default_factory=Validation3D)

    @model_validator(mode="after")
    def verify_provenance_links(self) -> Model3DSpec:
        ids = {p.id for p in self.provenance}
        if len(ids) != len(self.provenance):
            raise ValueError("provenance id values must be unique")
        if self.body.source_id not in ids:
            raise ValueError(f"body source_id is unknown: {self.body.source_id}")
        if self.material is not None and self.material.source_id not in ids:
            raise ValueError(f"material source_id is unknown: {self.material.source_id}")
        for note in self.technical_notes:
            if note.source_id not in ids:
                raise ValueError(f"technical_note source_id is unknown: {note.source_id}")
        for pp in self.validation.parameter_provenance:
            if pp.source_id is not None and pp.source_id not in ids:
                raise ValueError(f"parameter_provenance source_id is unknown: {pp.source_id}")
        return self
