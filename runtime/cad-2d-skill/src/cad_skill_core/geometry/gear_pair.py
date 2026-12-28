"""Parallel external gears in axial section, with a specified foreground tooth band."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from math import isclose
from typing import TYPE_CHECKING, Literal

from .entities import DrawingEntity, LineEntity, Point2D
from .gear_section import GearSectionParameters, SpurGearParameters, _write_section, build_gear_section

if TYPE_CHECKING:
    from ezdxf.entities import DXFGraphic
    from ezdxf.layouts import BaseLayout


@dataclass(frozen=True)
class MountedGear:
    """Axis center and signed ends of the straight fitted shaft, relative to that center."""

    params: SpurGearParameters | GearSectionParameters
    origin: Point2D
    shaft_span: tuple[float, float]


def draw_gear_pair_section(
    layout: BaseLayout, front: MountedGear, rear: MountedGear, *,
    axis: Literal["horizontal", "vertical"] = "vertical",
    layer_map: Mapping[str, str] | None = None, hatch_scale: float = 1.0,
) -> list[DXFGraphic]:
    """Draw both mounted wheels when the stated pitch cylinders are tangent.

    The caller selects the foreground from the assembly. Keep the full tooth
    of that wheel and clip the other only across the shared axial run. The
    given diameters must describe the working pitch at the stated locations.
    No shaft location, helix correction or contact ratio is inferred.
    """
    if not front.shaft_span or not rear.shaft_span:
        raise ValueError("both gear sections require fitted shaft spans")
    first, second = (
        build_gear_section(item.params, origin=item.origin, axis=axis, shaft_span=item.shaft_span,
                           source_id="gear-pair-" + name)
        for item, name in ((front, "front"), (rear, "rear"))
    )
    r = 0 if axis == "vertical" else 1
    a = 1 - r
    direction = 1 if rear.origin[r] > front.origin[r] else -1
    spacing = abs(rear.origin[r] - front.origin[r])
    ft, fp, fr = (d/2 for d in front.params.diameters())
    rt, rp, rr = (d/2 for d in rear.params.diameters())
    if (isinstance(front.params, SpurGearParameters) and isinstance(rear.params, SpurGearParameters)
            and not isclose(front.params.module_mm, rear.params.module_mm, abs_tol=1e-8)):
        raise ValueError("standard spur gears must have the same module")
    if not isclose(spacing, fp + rp, rel_tol=0, abs_tol=1e-6):
        raise ValueError("verify shaft spacing and actual working pitch diameters")
    if spacing <= max(ft + rr, rt + fr):
        raise ValueError("specified tip and opposite root have no radial clearance")

    def limits(item: MountedGear) -> tuple[float, float]:
        h = item.params.face_width / 2
        return item.origin[a] - h, item.origin[a] + h

    left, right = limits(front)
    begin, end = limits(rear)
    if min(right, end) - max(left, begin) <= 1e-6:
        raise ValueError("the specified tooth faces do not overlap")
    pitch = front.origin[r] + direction * fp
    front_tip = front.origin[r] + direction * ft
    rear_tip = rear.origin[r] - direction * rt
    rear_root = rear.origin[r] - direction * rr

    def point(along: float, radial: float) -> Point2D:
        return (radial, along) if r == 0 else (along, radial)

    def at(x: float, y: float) -> bool:
        return abs(x - y) <= 1e-6

    # Both generators extend their pitch line beyond the face. Merge the
    # common line once without changing the extension on either outer end.
    pitch_ends = []

    def shared_line(entity: DrawingEntity) -> bool:
        if (isinstance(entity, LineEntity) and entity.layer == "CENTER"
                and at(entity.start[r], pitch) and at(entity.end[r], pitch)):
            pitch_ends.extend((entity.start[a], entity.end[a]))
            return True
        return False

    visible_front = [e for e in first if not shared_line(e)]
    visible_rear = []
    for entity in second:
        if shared_line(entity):
            continue
        if isinstance(entity, LineEntity) and entity.layer == "OUTLINE":
            p, q = entity.start, entity.end
            if at(p[r], rear_tip) and at(q[r], rear_tip):
                for u, v in ((begin, min(end, left)), (max(right, begin), end)):
                    if v - u > 1e-6:
                        visible_rear.append(entity.model_copy(update={
                            "start": point(u, rear_tip), "end": point(v, rear_tip),
                        }))
                continue
            if (at(p[r], rear_root) and at(q[r], rear_tip) and at(p[a], q[a])
                    and left - 1e-6 <= p[a] <= right + 1e-6):
                # The small clearance from the exposed root to the foreground
                # tip remains visible. Never extend a line through the tooth.
                entity = entity.model_copy(update={"end": point(p[a], front_tip)})
        visible_rear.append(entity)
    if len(pitch_ends) != 4:
        raise ValueError("cannot identify both working pitch lines")
    visible_front.append(LineEntity(kind="line", layer="CENTER", source_id="gear-pair-pitch",
                                    start=point(min(pitch_ends), pitch), end=point(max(pitch_ends), pitch)))
    return (_write_section(layout, visible_front, layer_map, 45.0, hatch_scale)
            + _write_section(layout, visible_rear, layer_map, 135.0, hatch_scale))
