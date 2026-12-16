"""Corroborate visible circle geometry against actual circular STEP edges.

This does not infer manufacturing features, visibility, or which of several
co-projected edges is responsible for a silhouette.
"""

from __future__ import annotations

from collections import defaultdict
from math import atan2, hypot, isfinite, tau

import numpy as np

from cad_skill_core.geometry.entities import CircularEntity


_MATCH_MM = 0.0003  # Projected coordinates are rounded to four decimal places.
_MAX_VISIBLE = 256


def _covers_turn(arcs: list[tuple[float, float]], radius: float) -> bool:
    """Require union coverage on one plane. Duplicate arcs cannot close a gap."""
    if not isfinite(radius) or radius <= 0:
        return False
    epsilon = min(1e-7, 1e-6 / max(1.0, radius))
    intervals = []
    for angle, sweep in arcs:
        if not isfinite(angle) or not 0 < sweep <= tau + epsilon:
            return False
        start = angle % tau
        end = start + sweep
        intervals.append((start, min(end, tau)))
        if end > tau:
            intervals.append((0.0, end - tau))
    end = 0.0
    for a, b in sorted(intervals):
        if a > end + epsilon:
            return False
        end = max(end, b)
    return end >= tau - epsilon


def _circles_in_view(arcs, frame: np.ndarray) -> np.ndarray:
    """Return full STEP loci [horizontal, vertical, depth, radius] in model mm."""
    groups = defaultdict(list)
    for center, radius, axis, start, sweep in arcs:
        if not all(map(isfinite, (*center, radius, *axis, *start, sweep))):
            continue
        u, v, w = np.asarray(axis) @ frame
        if hypot(u, v) > 1e-8 or abs(abs(w) - 1.0) > 1e-8:
            continue
        point = np.asarray(center)
        x, y, z = (np.asarray(start) - point) @ frame
        if radius <= 0 or abs(z) > 1e-6 or abs(hypot(x, y) - radius) > 1e-6:
            continue
        angle = atan2(y, x)
        # Compare in the view's right-handed frame, independent of edge order.
        first = angle if w > 0 else angle - sweep
        key = tuple(round(float(a), 7) for a in (*(point @ frame), radius))
        groups[key].append((first, sweep))
    complete = [key for key, intervals in groups.items() if _covers_turn(intervals, key[3])]
    return np.asarray(complete, dtype=float).reshape(-1, 4)


def check_projected_circles(mesh, entities, view_indices, arcs, *, section_mode: str) -> dict:
    """Compare unscaled visible outlines with independent, complete STEP loci."""
    from .hlr_projector import _sanitize_non_degenerate_faces, _view_basis

    visible = {
        view: [i for i in indices if isinstance(entities[i], CircularEntity)
               and entities[i].is_full_circle and entities[i].layer == "OUTLINE"]
        for view, indices in view_indices.items()
        if view != "iso" and not (view == "front" and section_mode != "none")
    }
    count = sum(map(len, visible.values()))
    report = {
        "status": "not_applicable", "visible_circle_count": count, "matched_count": 0,
        "coordinate_system": "model_origin_view_axes_mm", "match_limit_mm": _MATCH_MM,
        "method": "coplanar_step_arc_union", "rows": [],
        "limitations": ["Only non-section orthographic outlines. Circles do not establish hole counts, depth or PMI."],
    }
    if not count:
        return report
    if count > _MAX_VISIBLE or len(arcs) > 8192:
        return {**report, "status": "budget_exceeded"}
    # Match the minimum of active vertices used in project_mesh_view_hlr.
    faces, _ = _sanitize_non_degenerate_faces(mesh.vertices, mesh.faces)
    if not len(faces):
        return {**report, "status": "unverified_mesh"}
    vertices = mesh.vertices[np.unique(faces)]
    for view, indices in visible.items():
        if not indices:
            continue
        frame = np.column_stack(_view_basis(view))
        origin = (vertices @ frame[:, :2]).min(axis=0)
        circles = _circles_in_view(arcs, frame)
        for index in indices:
            entity = entities[index]
            point = np.asarray(entity.center) + origin
            distances = np.max(np.abs(circles[:, (0, 1, 3)] - (*point, entity.radius)), axis=1)
            matches = np.nonzero(distances <= _MATCH_MM)[0]
            row = {
                "view": view, "entity_index": index,
                "center_uv_mm": [round(float(q), 7) for q in point],
                "diameter_mm": round(2 * entity.radius, 7), "matching_locus_count": len(matches),
                "max_coordinate_or_radius_error_mm": None,
            }
            if len(matches):
                best = matches[np.argmin(distances[matches])]
                row["max_coordinate_or_radius_error_mm"] = float(distances[best])
                report["matched_count"] += 1
            report["rows"].append(row)
    report["status"] = "matched" if report["matched_count"] == count else "incomplete"
    return report
