"""Resolve coincident strokes within one orthographic STEP view, in model mm."""
from __future__ import annotations

from collections import defaultdict

import numpy as np

from cad_skill_core.geometry.entities import CircularEntity, DrawingEntity, LineEntity, PolylineEntity


def _covered_ranges(intervals, cuts):
    """Union visible and hidden coverage separately, then subtract the visible part."""
    # Process the longest span first at a common start. Keep the first
    # original object for identical spans. Each hidden interval is visited
    # once and can only advance through the visible union.
    visible = []
    position = 0
    covered = {False: -float("inf"), True: -float("inf")}
    intervals.sort(key=lambda row: (row[0], row[1], -row[2]))
    for hidden, lo, hi, key in intervals:
        start = max(lo, covered[hidden])
        covered[hidden] = max(covered[hidden], hi)
        pieces = []
        if start < hi:
            if hidden:
                while position < len(visible) and visible[position][1] <= start:
                    position += 1
                while position < len(visible):
                    a, b = visible[position]
                    if a >= hi:
                        break
                    if a > start:
                        pieces.append((start, a))
                    start = max(b, start)
                    if b >= hi:
                        break
                    position += 1
            else:
                visible.append((start, hi))
            if start < hi:
                pieces.append((start, hi))
        if pieces != [(lo, hi)]:
            cuts[key] = [(a, b) for a, b in pieces if b - a > 1e-9]


def _axis(p, q):
    return int(abs(q[1] - p[1]) > abs(q[0] - p[0]))


def _segment_pieces(p, q, intervals):
    """Restore the emitting line's direction and preserve its exact uncut coordinates."""
    if intervals is None:
        yield p, q
        return
    axis = _axis(p, q)
    x, y = p[axis], q[axis]

    def point(a):
        if a == x:
            return p
        if a == y:
            return q
        z = p[1 - axis] + (a - x) / (y - x) * (q[1 - axis] - p[1 - axis])
        return (z, a) if axis else (a, z)

    if x < y:
        for lo, hi in intervals:
            yield point(lo), point(hi)
    else:
        for lo, hi in reversed(intervals):
            yield point(hi), point(lo)


def _arc_spans(curve):
    start = 0. if curve.is_full_circle else curve.start_angle % 360.
    end = start + curve.sweep
    yield start, min(360., end)
    if end > 360.:
        yield 0., end - 360.


def _same_projection(first, second):
    """Compare sampled curves in both directions, not their bounding boxes.

    Index-corresponding points can move along a chord when two B-Rep edges
    at different depths are sampled. Bound the transverse error as well as
    the absolute movement and both ends before discarding any hidden trace.
    """
    if np.max(np.abs(first[[0, -1]] - second[[0, -1]])) > 1e-6:
        second = second[::-1]
        if np.max(np.abs(first[[0, -1]] - second[[0, -1]])) > 1e-6:
            return False
    delta = first - second
    if np.max(np.abs(delta)) > 1e-4:
        return False
    for points in (first, second):
        edge = np.diff(points, axis=0)
        lengths = np.hypot(edge[:, 0], edge[:, 1])
        if (lengths <= 1e-6).any():
            return False
        for d in (delta[:-1], delta[1:]):
            if (np.abs(d[:, 0] * edge[:, 1] - d[:, 1] * edge[:, 0]) > lengths * 1e-6).any():
                return False
    return True


def _unique_sample_paths(entities):
    """Remove repeated complete hidden paths before clipping individual chords."""
    bins = defaultdict(list)
    discard = set()
    for layer in ("OUTLINE", "HIDDEN"):
        for index, item in enumerate(entities):
            if (not isinstance(item, PolylineEntity) or item.closed or item.layer != layer
                    or len(item.vertices) < 3):
                continue
            points = np.asarray(item.vertices)
            # Endpoint order must not matter for reverse paths.
            key = (item.source_id, len(points), *np.round(np.minimum(points[0], points[-1]), 3))
            others = bins[key]
            if layer == "HIDDEN" and any(_same_projection(points, ref) for ref in others):
                discard.add(index)
            elif len(others) < 64:
                others.append(points)
    return [item for idx, item in enumerate(entities) if idx not in discard] if discard else entities


def resolve_projected_visibility(entities: list[DrawingEntity]) -> list[DrawingEntity]:
    """Clip only repeated collinear or cocircular spans, preserving real openings.

    Mesh rounding and clipped B-Rep edges can both produce repeats after
    visibility is computed. Work on each view separately before binding
    dimensions. Never use contour proximity to close an actual opening.
    """
    if any(isinstance(item, PolylineEntity) for item in entities):
        entities = _unique_sample_paths(entities)
    groups = defaultdict(list)
    for index, item in enumerate(entities):
        if item.layer not in {"OUTLINE", "HIDDEN"}:
            continue
        hidden = item.layer == "HIDDEN"
        if isinstance(item, CircularEntity):
            key = (item.source_id, "arc", *[round(a, 8) for a in (*item.center, item.radius)])
            for i, (lo, hi) in enumerate(_arc_spans(item)):
                groups[key].append((hidden, lo, hi, (index, i)))
            continue
        if isinstance(item, LineEntity):
            vertices = (item.start, item.end)
        elif isinstance(item, PolylineEntity) and not item.closed:
            vertices = item.vertices
        else:
            continue
        for i, (p, q) in enumerate(zip(vertices, vertices[1:])):
            axis = _axis(p, q)
            x, y = p[axis], q[axis]
            if x == y:
                continue
            slope = (q[1 - axis] - p[1 - axis]) / (y - x)
            offset = p[1 - axis] - x * slope
            key = (item.source_id, axis, round(slope, 10), round(offset, 8))
            groups[key].append((hidden, min(x, y), max(x, y), (index, i)))

    cuts = {}
    for key, intervals in groups.items():
        if len(intervals) < 2:
            continue
        if key[1] != "arc":
            # A rounded key is only a candidate. Reject the bucket when
            # even one endpoint deviates, including at large coordinates.
            _, axis, slope, offset = key
            for _, _, _, (index, i) in intervals:
                item = entities[index]
                pair = (item.start, item.end) if isinstance(item, LineEntity) else item.vertices[i:i + 2]
                if any(abs(p[1 - axis] - p[axis] * slope - offset) > 5e-8 for p in pair):
                    break
            else:
                _covered_ranges(intervals, cuts)
            continue
        _covered_ranges(intervals, cuts)

    if not cuts:
        return entities
    changed = {index for index, _ in cuts}
    result = []
    for index, item in enumerate(entities):
        if index not in changed:
            result.append(item)
        elif isinstance(item, CircularEntity):
            for i, span in enumerate(_arc_spans(item)):
                for lo, hi in cuts.get((index, i), [span]):
                    result.append(item.model_copy(update={"start_angle": lo, "sweep": hi - lo}))
        elif isinstance(item, LineEntity):
            for p, q in _segment_pieces(item.start, item.end, cuts[index, 0]):
                result.append(item.model_copy(update={"start": p, "end": q}))
        else:
            # A trimmed polyline can have several separate runs. Do not
            # join across a removed span or replace a chord by a shortcut.
            runs = []
            for i, (p, q) in enumerate(zip(item.vertices, item.vertices[1:])):
                for start, end in _segment_pieces(p, q, cuts.get((index, i))):
                    if not runs or runs[-1][-1] != start:
                        runs.append([start])
                    runs[-1].append(end)
            result.extend(item.model_copy(update={"vertices": run}) for run in runs)
    return result
