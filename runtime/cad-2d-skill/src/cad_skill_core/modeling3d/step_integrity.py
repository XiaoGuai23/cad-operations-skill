"""Geometry and unit checks shared by STEP projection backends."""

from __future__ import annotations

from collections.abc import Mapping
from math import isclose, isfinite
from pathlib import Path
import re

import numpy as np


class StepIntegrityError(ValueError):
    """An incomplete or ambiguous STEP must not be retried with a more permissive reader."""


def valid_step_axis_3d(entities: Mapping[int, str], number: int | None) -> bool:
    """Ensure the axis can be normalised by both the STEP and XCAF readers."""
    from .step_xcaf import _iter_step_subentities, _parse_step_float_list_arg, _parse_step_ref_arg

    def fields(identifier, kind):
        return next((args for name, args in _iter_step_subentities(entities.get(identifier, "")) if name == kind), [])

    axis = fields(number, "AXIS2_PLACEMENT_3D")
    # The two optional directions default together as "$,$". Truncated
    # argument lists cannot establish the orientation of any descendant.
    if len(axis) != 4 or (axis[2] == "$") != (axis[3] == "$"):
        return False
    directions = []
    for position, kind in ((1, "CARTESIAN_POINT"), (2, "DIRECTION"), (3, "DIRECTION")):
        if position > 1 and axis[position] == "$":
            continue
        vector = fields(_parse_step_ref_arg(axis[position]), kind)
        values = _parse_step_float_list_arg(vector[1]) if len(vector) >= 2 else None
        if not values or len(values) != 3 or not np.isfinite(values).all():
            return False
        if kind == "DIRECTION":
            with np.errstate(over="ignore"):
                length = np.linalg.norm(values)
            if not np.isfinite(length):
                raise StepIntegrityError("STEP placement direction exceeds the normalisation range")
            if length <= 1e-12:
                return False
            directions.append((np.asarray(values) / length, length))
    if directions:
        # Both angular separation and projected X length must survive
        # normalisation, even for direction ratios far from unit length.
        (z, _), (x, length) = directions
        sine = np.linalg.norm(np.cross(z, x))
        if sine <= 1e-12 or sine * length <= 1e-12:
            return False
    return True


def _has_item_transform(path: Path) -> bool:
    """Bound working storage even on large single-part models."""
    token = b"ITEM_DEFINED_TRANSFORMATION"
    tail = b""
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            block = tail + chunk
            if token in block.upper():
                return True
            tail = block[1 - len(token):]
    return False


def validate_step_placement_axes(source: Path | Mapping[int, str]) -> None:
    """Check 3D item transforms before native transfer can dereference incomplete axes."""
    from .step_xcaf import _iter_step_subentities, _parse_step_entities_map, _parse_step_ref_arg

    if isinstance(source, Mapping):
        entities = source
    else:
        # Ordinary single parts do not need a second entity parse.
        path = Path(source)
        if not _has_item_transform(path):
            return
        entities = _parse_step_entities_map(path.read_text(encoding="utf-8", errors="replace"))
    checked = set()
    for rhs in entities.values():
        if "ITEM_DEFINED_TRANSFORMATION" not in rhs.upper():
            continue
        for name, args in _iter_step_subentities(rhs):
            if name != "ITEM_DEFINED_TRANSFORMATION":
                continue
            if len(args) != 4:
                raise StepIntegrityError("Incomplete STEP item transformation")
            for field in args[2:]:
                number = _parse_step_ref_arg(field)
                if number is None or number not in entities:
                    raise StepIntegrityError("Missing STEP item transformation reference")
                if number in checked:
                    continue
                checked.add(number)
                if (entities[number].upper().startswith("AXIS2_PLACEMENT_3D")
                        and not valid_step_axis_3d(entities, number)):
                    raise StepIntegrityError(f"Invalid STEP 3D placement axis #{number}")


def validate_step_shape(shape):
    """Keep every solid, omit auxiliary wires/edges/points, and reject loose faces."""
    from OCP.BRep import BRep_Builder
    from OCP.TopAbs import (
        TopAbs_COMPOUND, TopAbs_COMPSOLID, TopAbs_EDGE, TopAbs_SOLID, TopAbs_VERTEX, TopAbs_WIRE,
    )
    from OCP.TopoDS import TopoDS_Compound, TopoDS_Iterator
    from .step_brep import _solid_volumes

    pending, solids = [shape], []
    auxiliary = False
    while pending:
        item = pending.pop()
        if item.IsNull():
            raise StepIntegrityError("STEP contains a null shape")
        kind = item.ShapeType()
        if kind in (TopAbs_COMPOUND, TopAbs_COMPSOLID):
            children = TopoDS_Iterator(item)
            while children.More():
                pending.append(children.Value())
                children.Next()
        elif kind == TopAbs_SOLID:
            solids.append(item)
        elif kind in (TopAbs_EDGE, TopAbs_VERTEX, TopAbs_WIRE):
            auxiliary = True
        else:
            raise StepIntegrityError("STEP contains non-solid geometry (a loose face or shell)")
    if not solids:
        raise StepIntegrityError("STEP contains no solid geometry")
    if auxiliary:
        shape = TopoDS_Compound()
        builder = BRep_Builder()
        builder.MakeCompound(shape)
        for solid in reversed(solids):
            builder.Add(shape, solid)
    try:
        _solid_volumes(shape, "STEP")
    except ValueError as exc:
        raise StepIntegrityError(str(exc)) from exc
    return shape


def validate_step_triangles(triangles: np.ndarray, label: str) -> None:
    """Check closure per definition before touching solids can hide one another's holes."""
    if not triangles.size or not np.isfinite(triangles).all():
        raise StepIntegrityError(f"{label} has no finite triangulation")
    _, ids = np.unique(np.round(triangles.reshape(-1, 3), 4), axis=0, return_inverse=True)
    faces = ids.reshape(-1, 3)
    edges = np.concatenate([faces[:, [0, 1]], faces[:, [1, 2]], faces[:, [2, 0]]])
    edges.sort(axis=1)
    _, counts = np.unique(edges, axis=0, return_counts=True)
    if np.any(edges[:, 0] == edges[:, 1]) or np.any(counts != 2):
        raise StepIntegrityError(f"{label} has open or non-manifold edges")


def _source_scales(path: Path, *, fallback: bool) -> set[float]:
    from .exporters import _resolve_length_unit_mm, _STEP_SHAPEREP_RE
    from .step_xcaf import (
        _NAUO_ENTITY_NAMES, _detect_step_length_scale_mm, _iter_step_subentities, _parse_step_entities_map,
    )

    entities = _parse_step_entities_map(Path(path).read_bytes().decode("utf-8", errors="replace"))
    if not entities:
        raise StepIntegrityError("STEP contains empty geometry")
    validate_step_placement_axes(entities)
    contexts: set[int] = set()
    assignments: dict[int, list[int]] = {}
    lengths: set[int] = set()
    usage = False
    placements = False
    dependent_shape = False
    for number, rhs in entities.items():
        head = rhs[:64].upper()
        if head.startswith(("OPEN_SHELL", "SHELL_BASED_SURFACE_MODEL", "FACE_BASED_SURFACE_MODEL")):
            raise StepIntegrityError(f"STEP #{number} contains a loose surface or open shell")
        if "SHAPE_REPRESENTATION" in head and (rep := _STEP_SHAPEREP_RE.match(rhs)):
            contexts.add(int(rep.group(3)))
        if head.startswith(("CONTEXT_DEPENDENT_SHAPE_REPRESENTATION", "MAPPED_ITEM")):
            placements = True
            dependent_shape |= head.startswith("CONTEXT_DEPENDENT_SHAPE_REPRESENTATION")
        if "USAGE" in head or (head.startswith("(") and "USAGE" in rhs.upper()):
            kinds = {name for name, _ in _iter_step_subentities(rhs)}
            if kinds & _NAUO_ENTITY_NAMES:
                usage = True
            elif "ASSEMBLY_COMPONENT_USAGE" in kinds:
                raise StepIntegrityError("STEP assembly usage cannot be resolved as a single part")
        if not head.startswith(("(", "SI_UNIT", "LENGTH_UNIT", "GLOBAL_UNIT_ASSIGNED_CONTEXT")):
            continue
        if re.search(r"\bLENGTH_UNIT\s*\(", rhs, re.I):
            lengths.add(number)
        ctx = re.search(r"\bGLOBAL_UNIT_ASSIGNED_CONTEXT\s*\(\s*\(([^)]*)\)", rhs, re.I)
        if ctx:
            assignments[number] = [int(ref) for ref in re.findall(r"#(\d+)", ctx.group(1))]
    if dependent_shape and not usage:
        raise StepIntegrityError("STEP component placements have no resolvable assembly usage")
    if fallback and (placements or usage):
        raise StepIntegrityError("Analytic STEP fallback cannot preserve component placements")

    consumed: set[int] = set()

    def scale(uid: int) -> float:
        result = _resolve_length_unit_mm(entities, uid, consumed)
        if result is None or not isfinite(result) or result <= 0:
            raise StepIntegrityError(f"STEP length unit #{uid} cannot be converted to millimetres")
        return result

    scales: set[float] = set()
    if assignments:
        for context in contexts or assignments.keys():
            units = lengths.intersection(assignments.get(context, ()))
            if len(units) != 1:
                raise StepIntegrityError(f"STEP context #{context} has no unambiguous length unit")
            scales.add(scale(next(iter(units))))
    else:
        # Some older faceted files declare units without assigning a representation context.
        resolved = {uid: scale(uid) for uid in lengths}
        scales = {value for uid, value in resolved.items() if uid not in consumed}
        if len(scales) != 1:
            raise StepIntegrityError("STEP has no unambiguous length unit")
    if usage:
        # The XCAF fallback computes a single scale for instance translations. A different
        # active solid scale would otherwise leave plausible shapes at the wrong positions.
        placement_scale = _detect_step_length_scale_mm(entities)
        if any(not isclose(value, placement_scale, rel_tol=1e-10) for value in scales):
            raise StepIntegrityError("STEP assembly placement units disagree with the geometry scale")
    return scales


def validate_step_source(path: Path) -> None:
    _source_scales(path, fallback=False)


def analytic_fallback_scale_mm(path: Path) -> float:
    scales = _source_scales(path, fallback=True)
    if len(scales) != 1:
        raise StepIntegrityError("Analytic STEP fallback requires a single length unit")
    return next(iter(scales))
