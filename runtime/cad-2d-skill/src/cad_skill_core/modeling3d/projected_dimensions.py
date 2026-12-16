"""Conservative diameter callouts for one circular end view of an external solid."""

from __future__ import annotations

from math import atan2, hypot, pi
from typing import Any

import numpy as np

from cad_skill_core.geometry.entities import CircularEntity, DrawingEntity

from .mesh_kernel import SolidMesh3D


# HLR rounds projected coordinates to four decimal places in mm. This is a
# matching allowance for that representation, never a manufacturing tolerance.
_EPS = 0.0003


def _single_shell(faces: np.ndarray) -> bool:
    """Do not combine separate parts that happen to project onto a common axis."""
    # The importer has already welded vertices. Propagate minimum component
    # labels with path compression; decline ambiguous or very complex inputs.
    labels = np.arange(int(faces.max()) + 1)
    for _ in range(32):
        previous = labels[faces]
        minima = previous.min(axis=1)
        if np.all(previous == minima[:, None]):
            return bool(np.all(minima == minima[0]))
        np.minimum.at(labels, previous, minima[:, None])
        labels = labels[labels]
    return False


def _clear_disk(triangles: np.ndarray, radius: float) -> bool:
    """Reject any projected material inside the inscribed disk, including blind floors.

    Every triangle either contains the center or has a closest point on an edge.
    Testing the whole disk also catches shoulders missed by an axial ray.
    """
    near = triangles[(triangles.min(axis=1) <= radius).all(axis=1)
                     & (triangles.max(axis=1) >= -radius).all(axis=1)]
    if not len(near):
        return True
    edges = np.roll(near, -1, axis=1) - near
    cross = edges[:, :, 0] * near[:, :, 1] - edges[:, :, 1] * near[:, :, 0]
    if np.any((cross > 0).all(axis=1) | (cross < 0).all(axis=1)):
        return False
    lengths2 = np.sum(edges * edges, axis=2)
    t = np.clip(-np.sum(near * edges, axis=2) / np.maximum(lengths2, 1e-24), 0, 1)
    closest = near + t[:, :, None] * edges
    return bool(np.all(np.sum(closest * closest, axis=2) >= radius * radius))


def _wall_span(uvw: np.ndarray, faces: np.ndarray, circle: CircularEntity,
               *, outer: bool) -> tuple[float, float] | None:
    """Require a complete straight circular wall, not just a round silhouette."""
    xy = uvw[:, :2] - circle.center
    radial = np.hypot(xy[:, 0], xy[:, 1])
    radius = circle.radius
    if outer and radial.max() > radius + _EPS:
        return None
    on_wall = np.abs(radial - radius) <= _EPS
    wall_faces = faces[on_wall[faces].all(axis=1)]
    if not len(wall_faces):
        return None
    wall = uvw[wall_faces]
    normal = np.cross(wall[:, 1] - wall[:, 0], wall[:, 2] - wall[:, 0])
    # Ignore planar caps. Require the side faces to point radially outward
    # for the rim, inward for a bore. Never straighten a tapered wall.
    lateral = np.abs(normal[:, 2]) <= 1e-6 * np.linalg.norm(normal, axis=1)
    wall, normal = wall[lateral], normal[lateral]
    if len(wall) < 24:
        return None
    local = wall[:, :, :2] - circle.center
    sign = 1 if outer else -1
    if np.any(sign * np.sum(normal[:, :2] * local.mean(axis=1), axis=1) <= 0):
        return None
    z = wall[:, :, 2]
    lo, hi = float(z.min()), float(z.max())
    if hi - lo <= _EPS:
        return None
    # The side triangles must cover the entire unwrapped cylinder. A missing
    # sector, interrupted wall or separated stack of rings fails this test.
    chord = np.linalg.norm(local - np.roll(local, 1, axis=1), axis=2).max(axis=1)
    if chord.max() > 0.52 * radius:  # at least twelve facets around a circle
        return None
    angle = 2 * np.arcsin(chord / (2 * radius))
    covered = float(np.sum(angle * np.ptp(z, axis=1)) / 2)
    if abs(covered - 2 * pi * (hi - lo)) > 0.001 * (hi - lo):
        return None
    if not outer:
        apothem = float(np.sqrt(radius**2 - (0.5 * chord.max())**2))
        if not _clear_disk(xy[faces], apothem - _EPS):
            return None
    return lo, hi


def _pattern(rim: CircularEntity, holes: list[tuple[int, CircularEntity]]) -> dict[str, Any] | None:
    """Only a complete, same-diameter, equally spaced ring about the proven rim."""
    if len(holes) < 3:
        return None
    cx, cy = rim.center
    positions = [(c.center[0] - cx, c.center[1] - cy) for _, c in holes]
    radii = [hypot(x, y) for x, y in positions]
    pitch = round(sum(radii) / len(radii), 4)
    r = holes[0][1].radius
    if pitch <= r or pitch + r >= rim.radius or any(abs(d - pitch) > _EPS for d in radii):
        return None
    if any(abs(c.radius - r) > _EPS for _, c in holes):
        return None
    angles = sorted(atan2(y, x) for x, y in positions)
    step = 2 * pi / len(angles)
    gaps = np.diff([*angles, angles[0] + 2 * pi])
    if np.max(np.abs(gaps - step)) * pitch > 2 * _EPS:
        return None
    return {
        "count": len(holes), "hole_diameter_mm": round(2 * r, 4),
        "pcd_mm": round(2 * pitch, 4), "center_mm": [cx, cy],
        "member_indices": [idx for idx, _ in holes],
    }


def build_projected_diameters(
    mesh: SolidMesh3D, entities: list[DrawingEntity], view_indices: dict[str, list[int]], source_id: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Bind native dimensions to visible geometry. Append only a verified pitch circle."""
    from .hlr_projector import _view_basis

    evidence: dict[str, Any] = {
        "source": "projected_mesh", "status": "no_verified_rim", "owner_view": None,
        "outer_diameter_mm": None, "bore_diameter_mm": None, "hole_pattern": None,
        "method": "visible_circle_and_axial_wall",
        "limitations": [
            "One circular end view. Only straight walls and complete regular rings are dimensioned.",
            "Mesh-derived diameters only. No PMI, fit, tolerance, thread, hole depth or through designation.",
        ],
    }
    candidates = {
        name: [(i, entities[i]) for i in indices if isinstance(entities[i], CircularEntity)
               and entities[i].layer == "OUTLINE" and entities[i].is_full_circle]
        for name, indices in view_indices.items() if name in {"front", "top", "left", "right", "back", "bottom"}
    }
    count = sum(map(len, candidates.values()))
    if not count or not len(mesh.faces):
        return [], evidence
    # Avoid repeated mesh scans for very large parts or dense perforated sheets.
    if max(len(mesh.faces), len(mesh.vertices)) > 80000 or count > 96 or count * len(mesh.faces) > 2_000_000:
        evidence["status"] = "geometry_budget_exceeded"
        return [], evidence
    from .assembly_mates import _audit_part_mesh_topology

    if (mesh.faces.min() < 0 or mesh.faces.max() >= len(mesh.vertices)
            or not _audit_part_mesh_topology(mesh)["watertight"]):
        evidence["status"] = "unverified_mesh_topology"
        return [], evidence
    if not _single_shell(mesh.faces):
        evidence["status"] = "unverified_single_shell"
        return [], evidence

    for view, circles in candidates.items():
        if not circles:
            continue
        uvw = mesh.vertices @ np.column_stack(_view_basis(view))
        uvw[:, :2] -= uvw[np.unique(mesh.faces), :2].min(axis=0)
        rim_idx, rim = max(circles, key=lambda item: item[1].radius)
        rim_span = _wall_span(uvw, mesh.faces, rim, outer=True)
        if rim_span is None:
            continue
        evidence.update(status="verified", owner_view=view, outer_diameter_mm=round(2 * rim.radius, 4),
                        outer_entity_index=rim_idx)
        dimensions: list[dict[str, Any]] = []

        def add(idx: int, key: str, prefix: str = "⌀") -> None:
            dimensions.append({
                "kind": "diameter", "orientation": "diameter", "owner_view": view,
                "value": round(2 * entities[idx].radius, 4), "source_id": source_id,
                "target_entity_index": idx, "origin": "derived", "param_key": key, "prefix": prefix,
            })

        add(rim_idx, "outer_diameter")
        holes = []
        other_offsets = []
        for idx, circle in circles:
            if idx == rim_idx:
                continue
            span = _wall_span(uvw, mesh.faces, circle, outer=False)
            offset = hypot(circle.center[0] - rim.center[0], circle.center[1] - rim.center[1])
            if span is None:
                other_offsets.append(offset)
            elif offset <= _EPS and evidence["bore_diameter_mm"] is None:
                evidence["bore_diameter_mm"] = round(2 * circle.radius, 4)
                evidence["bore_entity_index"] = idx
                add(idx, "bore_diameter")
            elif max(abs(span[i] - rim_span[i]) for i in (0, 1)) <= _EPS:
                holes.append((idx, circle))
            else:
                other_offsets.append(offset)

        # One representative leader, preferably on the right, even if input
        # triangle order changes. Never create a pattern from an arbitrary subset.
        holes.sort(key=lambda item: (-item[1].center[0], -item[1].center[1]))
        pattern = _pattern(rim, holes)
        if pattern and not any(abs(off - pattern["pcd_mm"] / 2) <= _EPS for off in other_offsets):
            pitch = pattern["pcd_mm"] / 2
            idx = next((i for i in view_indices[view]
                        if isinstance(entities[i], CircularEntity) and entities[i].is_full_circle
                        and entities[i].layer == "CENTER" and entities[i].center == rim.center
                        and entities[i].radius == pitch), None)
            if idx is None:
                idx = len(entities)
                entities.append(CircularEntity(kind="circular", layer="CENTER", center=rim.center,
                                               radius=pitch, source_id=source_id))
                view_indices[view].append(idx)
            pattern["pitch_circle_index"] = idx
            evidence["hole_pattern"] = pattern
            add(holes[0][0], "bolt_hole_diameter", f"{len(holes)}×⌀")
            add(idx, "bolt_circle_diameter")
        return dimensions, evidence
    return [], evidence
