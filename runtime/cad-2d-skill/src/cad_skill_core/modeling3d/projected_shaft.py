"""Bind one local diameter to an independently checked STEP shaft section.

An end-view circle or two parallel lines alone cannot distinguish a shaft
from a square head, an interrupted wall, a sleeve or a hole. Only suggest a
reference measurement for review. No fit, tolerance or hole data is inferred.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import atan2, dist, isfinite, tau
from typing import Any

from cad_skill_core.geometry.entities import CircularEntity, LineEntity


# The mesh projector emits four decimals. These are matching limits in model
# mm, never a manufacturing allowance or a means to change a dimension.
_MODEL = 1e-6
_DRAWN = 0.0003
_MAX_FACES = 256
# For each rim view, the shaft axis in world coordinates, then side views
# ordered by preference. Only the existing first-angle orthographic set.
_AXES = {"left": (0, ("front", "top")), "front": (1, ("left", "top")),
         "top": (2, ("front", "left"))}


@dataclass(frozen=True)
class _Band:
    lo: float
    hi: float
    radius: float
    faces: tuple[int, ...]
    wall: tuple[float, float]
    toward_high: bool
    smaller_step: bool


def _each(shape, kind):
    from OCP.TopExp import TopExp_Explorer

    it = TopExp_Explorer(shape, kind)
    while it.More():
        yield it.Current()
        it.Next()


def _only_solid(shape):
    from OCP.TopAbs import TopAbs_FACE, TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    from .step_brep import _solid_volumes

    # Some exports include construction edges beside the solid. A separate
    # surface or even a second *identical* solid is not a construction edge.
    if TopExp_Explorer(shape, TopAbs_FACE, TopAbs_SOLID).More():
        return None
    solids = _each(shape, TopAbs_SOLID)
    solid = next(solids, None)
    if solid is None or next(solids, None) is not None:
        return None
    if any(i >= _MAX_FACES for i, _ in enumerate(_each(solid, TopAbs_FACE))):
        return None
    _solid_volumes(solid, "shaft")
    return solid


def _outer_radius(face, axis, center):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder
    from OCP.TopAbs import TopAbs_FORWARD, TopAbs_REVERSED

    surface = BRepAdaptor_Surface(face)
    if surface.GetType() != GeomAbs_Cylinder:
        return None
    cylinder = surface.Cylinder()
    direction = cylinder.Axis().Direction().Coord()
    if any(abs(direction[j]) > 1e-10 for j in range(3) if j != axis):
        return None
    location = cylinder.Location().Coord()
    if any(abs(location[j] - center[j]) > _MODEL for j in range(3) if j != axis):
        return None
    outside = TopAbs_FORWARD if cylinder.Direct() else TopAbs_REVERSED
    return cylinder.Radius() if face.Orientation() == outside else None


def _bands(solid, axis, center, rim):
    """Partition the axis at face bounds, including slots narrower than a sampling gap."""
    from OCP.Bnd import Bnd_Box
    from OCP.BRepBndLib import BRepBndLib
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopoDS import TopoDS

    faces = []
    for item in _each(solid, TopAbs_FACE):
        face = TopoDS.Face_s(item)
        box = Bnd_Box()
        BRepBndLib.AddOptimal_s(face, box, False, False)
        if box.IsVoid() or box.IsOpen():
            return []
        bounds = box.Get()
        if not all(map(isfinite, bounds)):
            return []
        radius = _outer_radius(face, axis, center)
        faces.append((bounds[axis], bounds[axis + 3], radius))
    if not any(r is not None and abs(r - rim) <= _DRAWN for _, _, r in faces):
        return []
    boundaries = sorted({x for a, b, _ in faces for x in (a, b)})
    result = []
    for lo, hi in zip(boundaries, boundaries[1:]):
        if hi - lo < 1.0:
            continue
        # Every surface intersecting the open slab must be on the same
        # outward cylinder. This excludes bores, cuts, tapers and keyways.
        active = tuple(i for i, (a, b, _) in enumerate(faces) if a < hi and b > lo)
        if not active:
            continue
        r = faces[active[0]][2]
        if r is None or not 0.5 < r < rim - 0.01 or hi - lo < r:
            continue
        if any(faces[i][2] is None or abs(faces[i][2] - r) > _MODEL for i in active):
            continue
        # A recess bounded by larger coaxial walls on both sides is
        # ambiguous even when its floor is round.
        larger = [(a, b) for a, b, other in faces if other is not None and other > r + _MODEL]
        if any(a < lo for a, _ in larger) and any(b > hi for _, b in larger):
            continue
        wall = max(faces[i][0] for i in active), min(faces[i][1] for i in active)
        toward_high = any(b <= lo + _MODEL for _, b in larger)
        smaller = any(other is not None and other < r - _MODEL
                      and (a > hi - _MODEL if toward_high else b < lo + _MODEL)
                      for a, b, other in faces)
        result.append(_Band(lo, hi, r, active, wall, toward_high, smaller))
    return sorted(result, key=lambda band: (band.lo - band.hi, band.lo))


def _section(solid, axis, center, station, radius):
    """Prove a single full circle, including cases split across the seam at 0°."""
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Section
    from OCP.GeomAbs import GeomAbs_Circle
    from OCP.TopAbs import TopAbs_EDGE
    from OCP.TopoDS import TopoDS
    from OCP.gp import gp_Dir, gp_Pln, gp_Pnt

    xyz = list(center)
    xyz[axis] = station
    normal = gp_Dir(*(int(i == axis) for i in range(3)))
    cut = BRepAlgoAPI_Section(solid, gp_Pln(gp_Pnt(*xyz), normal), False)
    cut.Build()
    if not cut.IsDone():
        return None
    intervals = []
    segments = 0
    for edge in _each(cut.Shape(), TopAbs_EDGE):
        c = BRepAdaptor_Curve(TopoDS.Edge_s(edge))
        if c.GetType() != GeomAbs_Circle:
            return None
        circle = c.Circle()
        if (abs(circle.Radius() - radius) > _MODEL or dist(circle.Location().Coord(), xyz) > _MODEL
                or not circle.Axis().Direction().IsParallel(normal, 1e-9)):
            return None
        lo, hi = c.FirstParameter(), c.LastParameter()
        span = hi - lo
        if not 0 < span <= tau + 1e-9:
            return None
        # A cyclic pair of axes has the positive section normal. Follow the
        # underlying curve, independently of the orientation of the edge.
        t = lo if circle.Axis().Direction().Dot(normal) > 0 else hi
        p = c.Value(t).Coord()
        i, j = (axis + 1) % 3, (axis + 2) % 3
        start = atan2(p[j] - xyz[j], p[i] - xyz[i]) % tau
        end = start + span
        intervals.append((start, min(end, tau)))
        if end > tau:
            intervals.append((0.0, end - tau))
        segments += 1
    stop = 0.0
    for a, b in sorted(intervals):
        if abs(stop - a) > 1e-7:
            return None
        stop = b
    if not segments or abs(stop - tau) > 1e-7:
        return None
    return {"station_mm": station, "arc_count": segments, "diameter_mm": 2 * radius}


def _visible_pair(entities, indices, view, origin, center, axis, band):
    """Two actual opposing generatrices, never a pair recovered from hidden layers."""
    from .hlr_projector import _view_basis

    frame = _view_basis(view)[:2]
    axial = 0 if frame[0][axis] else 1
    radial = 1 - axial
    sign = float(frame[axial][axis])
    mid = float(frame[radial] @ center) - origin[radial]
    sides = ([], [])
    for index in indices:
        e = entities[index]
        if not isinstance(e, LineEntity) or e.layer != "OUTLINE":
            continue
        p, q = e.start, e.end
        if abs(p[radial] - q[radial]) > _MODEL:
            continue
        a, b = sorted(sign * (x[axial] + origin[axial]) for x in (p, q))
        if a > band.lo + _DRAWN or b < band.hi - _DRAWN:
            continue
        offset = p[radial] - mid
        if abs(offset) > band.radius + _DRAWN:
            return None
        if abs(abs(offset) - band.radius) <= _DRAWN:
            sides[int(offset > 0)].append((index, a, b, offset))
    if any(len(side) != 1 for side in sides):
        return None
    left, right = (side[0] for side in sides)
    if dist(left[1:3], right[1:3]) > _DRAWN:
        return None
    width = right[3] - left[3]
    # A sheet translation can put a half-step on the other side of a
    # floating-point rounding boundary. Never freeze the label to mask it.
    nominal = round(2 * band.radius, 2)
    if (abs(width - 2 * band.radius) > _DRAWN or round(width, 2) != nominal
            or max(abs(2 * band.radius - nominal), abs(width - nominal)) >= 0.005 - _MODEL):
        return None
    # HLR can join a cylinder and a square across flats into one line.
    # Its far endpoint belongs to the square, even though the width matches.
    if any(edge[1] < band.wall[0] - _DRAWN or edge[2] > band.wall[1] + _DRAWN for edge in (left, right)):
        return None
    high = band.toward_high == (sign > 0)
    return {"view": view, "entity_indices": [left[0], right[0]],
            "placement": ("top" if high else "bottom") if axial else ("right" if high else "left"),
            "orientation": "vertical" if radial else "horizontal",
            "interval_mm": list(left[1:3]), "span_mm": width,
            # Lead across the proven section if a second coaxial step
            # between this one and the end could be mistaken for the target.
            "inside_at_mm": (sign * (band.lo + band.hi) / 2 - origin[axial]) if band.smaller_step else None}


def _verify_tangencies(solid, axis, center, band, pairs, entities, origin):
    """A through slot can interrupt the disk while leaving a visible generator.

    The three disks prove only their section stations. Independently check
    *both potential drafting ends* on the trimmed, oriented cylinder faces.
    A matching projection coordinate or an untrimmed cylinder is insufficient.
    """
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeVertex
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    from OCP.TopAbs import TopAbs_FACE
    from OCP.gp import gp_Pnt
    from .hlr_projector import _view_basis

    if len(band.faces) > 8:
        return False
    faces = [f for i, f in enumerate(_each(solid, TopAbs_FACE)) if i in band.faces]
    for pair in pairs:
        view = pair["view"]
        uv = _view_basis(view)[:2]
        offset = origin(view)
        radial = int(pair["orientation"] == "vertical")
        axial = 1 - radial
        errors = []
        for side, index in enumerate(pair["entity_indices"]):
            entity = entities[index]
            for point in (entity.start, entity.end):
                xyz = center + (2 * side - 1) * band.radius * uv[radial]
                xyz[axis] = uv[axial][axis] * (point[axial] + offset[axial])
                vertex = BRepBuilderAPI_MakeVertex(gp_Pnt(*xyz)).Vertex()
                distances = []
                for face in faces:
                    test = BRepExtrema_DistShapeShape(vertex, face)
                    if test.IsDone():
                        distances.append(float(test.Value()))
                if not distances or not 0 <= min(distances) <= _DRAWN:
                    return False
                errors.append(min(distances))
        pair["max_tangent_error_mm"] = max(errors)
        pair["edge_points_mm"] = [
            list(point) for i in pair["entity_indices"] for point in (entities[i].start, entities[i].end)
        ]
    return True


def _projected_axis(meta, dims, entities, indices):
    """Check both the end rim and the remaining axial measurement."""
    if (meta.get("status") != "verified" or set(indices) != set(_AXES)
            or len(dims) != 2 or meta.get("owner_view") not in _AXES):
        return None
    end = meta["owner_view"]
    axis, sides = _AXES[end]
    envelope = meta["envelope"]
    if (envelope.get("step_bounds_status") != "corroborated"
            or envelope.get("reprojection", {}).get("status", "corroborated") != "corroborated"):
        return None
    edge = meta["outer_entity_index"]
    rim = entities[edge]
    if (edge not in indices[end] or not isinstance(rim, CircularEntity) or not rim.is_full_circle
            or rim.layer != "OUTLINE" or not any(
                row["entity_index"] == edge and row["view"] == end and row["matching_locus_count"] > 0
                for row in meta.get("circle_edge_check", {}).get("rows", []))):
        return None
    bbox = envelope["step_bounds_mm"]
    length = bbox[axis+3] - bbox[axis]
    if any(abs(bbox[j+3] - bbox[j] - 2 * rim.radius) > _DRAWN for j in range(3) if j != axis):
        return None
    if not (dims[0]["kind"] == "linear" and dims[0]["value"] == round(length, 2)
            and dims[0]["owner_view"] == ("left" if axis == 1 else "front")
            and dims[0]["orientation"] == ("vertical" if axis == 2 else "horizontal")
            and dims[1].get("param_key") == "outer_diameter" and dims[1].get("target_entity_index") == edge
            and dims[1]["owner_view"] == end and abs(dims[1]["value"] - 2 * rim.radius) <= _DRAWN):
        return None
    return axis, sides, rim, [(bbox[i]+bbox[i+3]) / 2 for i in range(3)]


def _measure(shape, meta, entities, indices, check):
    from cad_skill_core.geometry.shaft_binding import wider_end
    from .hlr_projector import _view_basis, _solid_step_bounds

    axis, sides, rim, center = check
    solid = _only_solid(shape)
    if solid is None:
        return "requires_one_simple_solid"
    bounds = _solid_step_bounds(solid)
    envelope = meta["envelope"]
    if bounds is None or dist(bounds, envelope["step_bounds_mm"]) > _MODEL:
        return "different_model_bounds"
    corners = envelope["mesh_bounds_mm"]

    def origin(view):
        # Only cardinal views. The original mesh frame is retained after
        # re-projection from STEP, even when the analytic bounds are larger.
        return [min(float(v @ corners[:3]), float(v @ corners[3:])) for v in _view_basis(view)[:2]]

    end = meta["owner_view"]
    center_uv = [float(v @ center) - o for v, o in zip(_view_basis(end)[:2], origin(end))]
    if dist(center_uv, rim.center) > _DRAWN:
        return "rim_off_axis"
    bands = _bands(solid, axis, center, rim.radius)
    if not bands:
        return "no_uninterrupted_outer_band"
    for index, band in enumerate(bands):
        pairs = [_visible_pair(entities, indices[v], v, origin(v), center, axis, band) for v in sides]
        if all(pairs):
            if index + 1 < len(bands):
                other = bands[index + 1]
                if band.hi - band.lo - (other.hi - other.lo) <= _DRAWN:
                    return "ambiguous_band"
            break
        if index == 3:
            return "missing_opposed_outlines"
    else:
        return "missing_opposed_outlines"
    if not _verify_tangencies(solid, axis, center, band, pairs, entities, origin):
        return "unconfirmed_cylinder_endpoints"
    # Prefer the view whose visible wall reaches furthest away from the
    # larger shoulder, reducing extension lines through material.
    pairs.sort(key=lambda p: -p["interval_mm"][1] if band.toward_high else p["interval_mm"][0])
    if pairs[0]["inside_at_mm"] is None and wider_end(pairs[0], entities, indices[pairs[0]["view"]]):
        # A square head or flared cone can cover both projected extension
        # lines. Point at the verified middle section instead.
        for pair in pairs:
            view = pair["view"]
            axial = int(pair["orientation"] == "horizontal")
            sign = float(_view_basis(view)[axial][axis])
            pair["inside_at_mm"] = sign * (band.lo + band.hi) / 2 - origin(view)[axial]
    sections = []
    for fraction in (0.2, 0.5, 0.8):
        station = band.lo + (band.hi - band.lo) * fraction
        section = _section(solid, axis, center, station, band.radius)
        if section is None:
            return "section_not_one_circle"
        sections.append(section)
    return {"status": "measured_for_review", "axis": "XYZ"[axis],
            "diameter_mm": band.radius * 2, "interval_mm": [band.lo, band.hi],
            "wall_interval_mm": list(band.wall), "face_indices": list(band.faces),
            "side_views": pairs, "sections": sections}


def review_shaft(path, step_sha256: str, meta: dict, dims: list[dict], entities, indices) -> dict[str, Any]:
    """Measure while the verified STEP still exists, before publishing a sheet."""
    from cad_skill_core.revision.common import sha256_file
    from .step_brep import read_step
    from .step_integrity import StepIntegrityError

    check = _projected_axis(meta, dims, entities, indices)
    if check is None:
        return {"status": "skipped", "reason": "requires_verified_end_and_length"}
    if sha256_file(path) != step_sha256:
        raise ValueError("STEP changed before checking the shaft diameter")
    try:
        result = _measure(read_step(path), meta, entities, indices, check)
    except StepIntegrityError:
        raise
    except (ImportError, RuntimeError, ValueError):
        result = "section_unavailable"
    except Exception as exc:
        # OCCT's Python bindings map native errors to distinct direct
        # Exception subclasses. Never suppress Python or filesystem errors.
        if not type(exc).__module__.startswith("OCP."):
            raise
        result = "section_unavailable"
    if sha256_file(path) != step_sha256:
        raise ValueError("STEP changed while checking the shaft diameter")
    if isinstance(result, str):
        return {"status": "skipped", "reason": result, "step_sha256": step_sha256}
    result["step_sha256"] = step_sha256
    result["review_required"] = True
    return result


def apply_shaft_review(spec, standard, proof: dict, source_id: str):
    """Add the requested reference measurement only if the base sheet still fits."""
    from cad_skill_core.geometry.shaft_binding import SHAFT_KEY, SHAFT_REVIEW_NOTE, projection_digest
    from cad_skill_core.layout import LayoutOverflowError, plan_layout
    from cad_skill_core.schema.models import Dimension, SourcedText

    if proof["status"] == "measured_for_review":
        candidate = spec.model_copy(deep=True)
        meta = candidate.geometry.parameters["dimension_metadata"]
        meta["shaft_review"] = proof
        side = proof["side_views"][0]
        candidate.dimensions.append(Dimension(
            kind="linear", value=round(proof["diameter_mm"], 2),
            owner_view=side["view"], orientation=side["orientation"],
            origin="derived", source_id=source_id, prefix="⌀", param_key=SHAFT_KEY,
        ))
        meta["dimension_count"] = len(candidate.dimensions)
        proof["projection_sha256"] = projection_digest(candidate)
        note = SHAFT_REVIEW_NOTE
        candidate.requirements.technical_notes.append(SourcedText(text=note, source_id=source_id))
        try:
            plan = plan_layout(candidate, standard)
            if _fits_annotations(candidate, standard, plan):
                candidate.validation.assumptions.append(note)
                return candidate, note
        except LayoutOverflowError:
            pass
        proof = {"status": "skipped", "reason": "shaft_layout_overflow", "step_sha256": proof["step_sha256"]}
        note = "版面空间不足，保留原尺寸。请放大图幅或调整比例后复核杆径。"
    else:
        note = "未找到可独立补标的杆段，请对照原模型复核。"
    # The fallback must fit the same page even if there is no room for a
    # further technical note. Keep the reason in the report and spec.
    spec.geometry.parameters["dimension_metadata"]["shaft_review"] = proof
    spec.validation.assumptions.append(note)
    return spec, note


def _fits_annotations(spec, standard, plan) -> bool:
    """Check the actual text and arrow layout before publishing the optional label."""
    from pathlib import Path
    from tempfile import TemporaryDirectory

    import ezdxf
    from cad_skill_core.geometry.dxf_writer import write_dxf
    from cad_skill_core.layout.annotations import apply_annotations
    from cad_skill_core.pipeline import PipelineOptions, _resolve_fonts

    fonts = _resolve_fonts(spec, PipelineOptions(run_autocad=False))
    with TemporaryDirectory(prefix="shaft-layout-") as temp:
        path = Path(temp) / "check.dxf"
        write_dxf(spec, standard, fonts, path)
        document = ezdxf.readfile(path)
        apply_annotations(document, plan, spec, standard, fonts)
    return True
