"""Keep an optional local shaft measurement tied to its original projection."""
from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

from .entities import CircularEntity, LineEntity, PolylineEntity

if TYPE_CHECKING:
    from cad_skill_core.schema.models import DrawingSpec


SHAFT_KEY = "step_shaft_diameter"
SHAFT_REVIEW_NOTE = "杆段直径取自实体截面，仅供审图，禁止用于加工。"
_EDGE_TOL = 0.0003  # Same four-decimal HLR output as the original measurement.


def projection_digest(spec: DrawingSpec) -> str:
    """Detect stale geometry, sections or dimensions when the saved spec is laid out again.

    Hash only the model, its provenance and dimensions. Changing the sheet
    size, scale or drawing title does not change a shaft measurement.
    """
    geometry = spec.geometry.model_dump(mode="json")
    geometry["parameters"]["dimension_metadata"]["shaft_review"].pop("projection_sha256", None)
    data = [geometry, [d.model_dump(mode="json") for d in spec.dimensions], spec.requirements.views]
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode("utf-8")).hexdigest()


def wider_end(side: dict, entities, indices) -> bool:
    """An extension past a wider head could appear to start on that head."""
    radial = int(side["orientation"] == "vertical")
    axial = 1 - radial
    points = side["edge_points_mm"]
    lo, hi = points[0][radial], points[2][radial]
    sign = 1 if side["placement"] in ("top", "right") else -1
    end = max(sign * p[axial] for p in points)

    def beyond(p, q):
        return max(sign * p[axial], sign * q[axial]) > end + _EDGE_TOL and (
            min(p[radial], q[radial]) < lo - _EDGE_TOL or max(p[radial], q[radial]) > hi + _EDGE_TOL
        )

    for i in indices:
        edge = entities[i]
        if edge.layer != "OUTLINE":
            continue
        if isinstance(edge, LineEntity):
            if beyond(edge.start, edge.end):
                return True
        elif isinstance(edge, PolylineEntity):
            if any(beyond(p, q) for p, q in zip(edge.vertices, edge.vertices[1:])):
                return True
        elif isinstance(edge, CircularEntity):
            # A partial arc's full circle is a conservative bound.
            x, y = edge.center
            r = edge.radius
            if beyond((x - r, y - r), (x + r, y + r)):
                return True
        else:
            return True
    return False


def _check_axial_span(proof: dict, side: dict, points: list, mesh: list) -> bool:
    """Bind the station to both actual generators in the saved first-angle view."""
    axis = {"X": 0, "Y": 1, "Z": 2}[proof["axis"]]
    view = side["view"]
    # Front +X/+Z, top +X/+Y, left -Y/+Z. Use the original mesh frame.
    axial = int(axis == 2 or (axis == 1 and view == "top"))
    sign = -1 if axis == 1 and view == "left" else 1
    origin = mesh[axis + (3 if sign < 0 else 0)]
    if side["orientation"] != ("horizontal" if axial else "vertical"):
        raise ValueError("Shaft direction does not match the view")
    lo, hi = proof["interval_mm"]
    start, end = side["interval_mm"]
    wall_start, wall_end = proof["wall_interval_mm"]
    if not (wall_start - _EDGE_TOL <= start <= lo + _EDGE_TOL
            and hi - _EDGE_TOL <= end <= wall_end + _EDGE_TOL):
        raise ValueError("Shaft outlines do not span the measured section")
    station = side["inside_at_mm"]
    if station is not None and abs(station - sign * ((lo + hi) / 2 - origin)) > _EDGE_TOL:
        raise ValueError("Shaft arrow is not at the measured section")
    for pair in (points[:2], points[2:]):
        low, high = sorted(p[axial] for p in pair)
        actual = sorted(origin + sign * u for u in (low, high))
        if (abs(start - actual[0]) > _EDGE_TOL or abs(end - actual[1]) > _EDGE_TOL
                or (station is not None and not low < station < high)):
            raise ValueError("Shaft arrow falls outside its outlines")
    # Both views must refer to the same physical end, including reversed Y.
    return (side["placement"] in ("top", "right")) == (sign > 0)


def validate_shaft_binding(spec: DrawingSpec) -> None:
    """Validate before layout can take a fallback for an unassigned dimension."""
    params = spec.geometry.parameters
    meta = params.get("dimension_metadata")
    proof = meta.get("shaft_review") if isinstance(meta, dict) else None
    labels = [d for d in spec.dimensions if d.param_key == SHAFT_KEY]
    external = params.get("projected_from_3d_file") or params.get("source_import")
    if external and any(
        d.kind == "linear" and d.origin == "derived" and d.prefix == "⌀"
        and d.target_entity_index is None and d.param_key != SHAFT_KEY for d in spec.dimensions
    ):
        raise ValueError("Unbound shaft diameter in external projection")
    if not isinstance(proof, dict) or proof.get("status") != "measured_for_review":
        if labels:
            raise ValueError("Shaft dimension needs a measured section")
        return
    try:
        if (len(labels) != 1 or not params.get("projected_from_3d_file")
                or proof["projection_sha256"] != projection_digest(spec)):
            raise ValueError("Shaft measurement no longer matches the projection")
        source = params["source_import"]
        step_hash = source.get("step_sha256", source["source_sha256"])
        dim = labels[0]
        if not (any(s.id == dim.source_id and s.file == params["projected_from_3d_file"]
                    and s.locator == "3D-BRep/Mesh" for s in spec.provenance)
                and any(n.source_id == dim.source_id and n.text == SHAFT_REVIEW_NOTE
                        for n in spec.requirements.technical_notes)):
            raise ValueError("Shaft review needs the source and the visible review note")
        diameter = proof["diameter_mm"]
        first, second = proof["side_views"]
        lo, hi = proof["interval_mm"]
        sections = proof["sections"]
        a, b, c = (s["station_mm"] for s in sections)
        if not (
            proof["step_sha256"] == step_hash and len(step_hash) == 64 and proof["review_required"] is True
            and meta["status"] == "verified" and params["section_mode"] == "none"
            and dim.kind == "linear" and dim.prefix == "⌀" and dim.target_entity_index is None
            and dim.suffix is None and dim.tolerance_upper is None and dim.tolerance_lower is None
            and meta["dimension_count"] == len(spec.dimensions)
            and dim.origin == "derived" and dim.value == round(diameter, 2)
            and meta["owner_view"] == {"X": "left", "Y": "front", "Z": "top"}[proof["axis"]]
            and dim.owner_view == first["view"] and dim.orientation == first["orientation"]
            and {first["view"], second["view"], meta["owner_view"]} == {"front", "top", "left"}
            and lo < a < b < c < hi and all(s["diameter_mm"] == diameter for s in sections)
            and all(abs(u - (lo + (hi - lo) * fraction)) <= 1e-6
                    for u, fraction in zip((a, b, c), (0.2, 0.5, 0.8)))
            and (first["inside_at_mm"] is None) == (second["inside_at_mm"] is None)
        ):
            raise ValueError("Inconsistent shaft section or dimension")
        ends = set()
        for side in (first, second):
            ids = side["entity_indices"]
            view = spec.geometry.view_entity_indices[side["view"]]
            radial = int(side["orientation"] == "vertical")
            if not (
                side["orientation"] in {"horizontal", "vertical"}
                and side["placement"] in (("left", "right") if radial else ("top", "bottom"))
                and len(ids) == 2 and ids[0] != ids[1]
                and all(type(i) is int and 0 <= i and i in view for i in ids)
                and 0 <= side["max_tangent_error_mm"] <= _EDGE_TOL
            ):
                raise ValueError("Shaft measurement lost its side view")
            edges = [spec.geometry.entities[i] for i in ids]
            if not all(isinstance(e, LineEntity) and e.layer == "OUTLINE" for e in edges):
                raise ValueError("Shaft measurement needs two visible outlines")
            points = [list(p) for e in edges for p in (e.start, e.end)]
            width = points[2][radial] - points[0][radial]
            if (side["edge_points_mm"] != points or abs(width - diameter) > _EDGE_TOL
                    or abs(width - side["span_mm"]) > _EDGE_TOL
                    or round(width, 2) != dim.value
                    or any(abs(e.start[radial] - e.end[radial]) > 1e-6 for e in edges)):
                raise ValueError("Shaft measurement lost its outline endpoints")
            ends.add(_check_axial_span(proof, side, points, meta["envelope"]["mesh_bounds_mm"]))
        if len(ends) != 1:
            raise ValueError("Shaft dimensions refer to opposite ends")
        if first["inside_at_mm"] is None and wider_end(
            first, spec.geometry.entities, spec.geometry.view_entity_indices[first["view"]]
        ):
            raise ValueError("Shaft extension would pass a wider end")
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ValueError("Incomplete shaft measurement evidence") from exc
