"""Advisory planar registration for small DXF modelspaces.

Never apply this fit to a source drawing, an overlay or an acceptance decision.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import io
from itertools import combinations
import math
from typing import Any

from ezdxf.lldxf.tagger import ascii_tags_loader, binary_tags_loader
from ezdxf.lldxf.tags import group_tags
from ezdxf.lldxf.tagwriter import TagCollector
from ezdxf.math import Matrix44

from cad_skill_core.cad_drivers.roundtrip import _duplicate_handle_issue
from cad_skill_core.dxf_safety import BINARY_DXF_SENTINEL
from cad_skill_core.revision.common import snapshot_modelspace, values_close
from .vector_comparison import DrawingView, _categories, _details, _DETAIL_LIMIT


# Exhaustive two-point hypotheses are cubic in the number of landmarks.
_MODEL_LIMIT = 64
_FILE_LIMIT = 2 * 1024 * 1024
_SUPPORTED = {"LINE", "CIRCLE", "ARC", "LWPOLYLINE", "TEXT", "MTEXT", "DIMENSION"}


class _Pending(ValueError):
    """A specific reason why the strict comparison needs manual interpretation."""


def _check_serialized_ids(view: DrawingView) -> None:
    # Importers can invent missing handles, even if the two loaded sets agree.
    if _duplicate_handle_issue(view.path):
        raise _Pending("duplicate_handles")
    data = view.path.read_bytes()
    if data.startswith(BINARY_DXF_SENTINEL):
        tags = binary_tags_loader(data)
    else:
        tags = ascii_tags_loader(io.StringIO(data.decode("utf-8-sig", errors="surrogateescape")))
    section = ""
    kind = ""
    raw = {}
    for record in group_tags(tags):
        kind = record[0].value.strip().upper()
        if kind == "SECTION":
            section = record.get_first_value(2).strip().upper()
        elif kind == "ENDSEC":
            section = ""
        elif section == "ENTITIES":
            handles = [t.value.strip().upper() for t in record if t.code == 5]
            if len(handles) != 1 or not handles[0] or int(handles[0], 16) <= 0:
                raise _Pending("invalid_serialized_handles")
            raw[handles[0]] = kind
    if kind != "EOF" or section:
        raise _Pending("incomplete_drawing")
    if any(raw.get(h) != e.dxftype() for h, e in view.entities.items()):
        raise _Pending("invalid_serialized_handles")


def _check_geometry(e, tags):
    if e.has_extension_dict or e.proxy_graphic or (e.dxftype() == "MTEXT" and e.has_columns):
        raise _Pending("unsupported_entity")
    if tuple(e.dxf.get("extrusion", (0, 0, 1))) != (0, 0, 1):
        raise _Pending("non_planar_geometry")
    if ((e.dxftype() == "LINE" and e.dxf.start == e.dxf.end)
            or (e.dxftype() == "LWPOLYLINE" and len(e) < 2)
            or (e.dxftype() in ("CIRCLE", "ARC") and e.dxf.radius <= 0)):
        raise _Pending("invalid_geometry")
    for code, value in tags:
        if isinstance(value, float) and not math.isfinite(value):
            raise _Pending("invalid_geometry")
        if 30 <= code <= 39 and value != 0:
            raise _Pending("non_planar_geometry")


def _check_dimension(entity, seen, arrows):
    """Allow simple, independent linear dimensions and their arrow symbols."""
    name = entity.dxf.get("geometry", "").upper()
    block = entity.doc.blocks.get(name)
    if (entity.dimtype not in (0, 1) or entity.dxf.hasattr("insert")
            or not name.startswith("*D") or name in seen or not block
            or block.block.is_xref or block.block.is_xref_overlay):
        raise _Pending("unsupported_dimension")
    seen.add(name)
    for child in block:
        _check_geometry(child, TagCollector.dxftags(child))
        if child.dxftype() == "INSERT":
            arrow = entity.doc.blocks.get(child.dxf.name)
            if (child.attribs or child.dxf.row_count != 1 or child.dxf.column_count != 1
                    or not arrow or arrow.block.is_xref or arrow.block.is_xref_overlay):
                raise _Pending("complex_dimension_block")
            if arrow.name not in arrows:
                for e in arrow:
                    if e.dxftype() not in {"LINE", "SOLID", "CIRCLE", "LWPOLYLINE"}:
                        raise _Pending("complex_dimension_block")
                    _check_geometry(e, TagCollector.dxftags(e))
                arrows.add(arrow.name)
        elif child.dxftype() not in (_SUPPORTED - {"DIMENSION"}) | {"POINT", "SOLID"}:
            raise _Pending("complex_dimension_block")


def _check_drawing(view: DrawingView) -> float:
    """Validate the input and measure the full model's coordinate span."""
    if (len(view.entities) > _MODEL_LIMIT or len(view.doc.entitydb) > 2048
            or view.path.stat().st_size > _FILE_LIMIT):
        raise _Pending("drawing_limit_exceeded")
    _check_serialized_ids(view)
    seen, arrows = set(), set()
    xs, ys = [], []
    for h, e in view.entities.items():
        kind = e.dxftype()
        if kind not in _SUPPORTED:
            raise _Pending("unsupported_entity")
        _check_geometry(e, view.snapshots[h])
        if kind == "DIMENSION":
            _check_dimension(e, seen, arrows)
        for code, value in view.snapshots[h]:
            if 10 <= code <= 16:
                xs.append(value)
            elif 20 <= code <= 26:
                ys.append(value)
        if kind in ("CIRCLE", "ARC"):
            x, y, _ = e.dxf.center
            r = e.dxf.radius
            xs.extend((x - r, x + r))
            ys.extend((y - r, y + r))
    return math.hypot(max(xs) - min(xs), max(ys) - min(ys)) if xs and ys else 0.0


@dataclass(frozen=True)
class _Landmark:
    handle: str
    source: complex
    target: complex
    source_size: float | complex
    target_size: float | complex

    def agrees(self, a, b, tol):
        # Preserve the line's direction as well as its midpoint and length.
        factor = a if isinstance(self.source_size, complex) else abs(a)
        return (abs(a * self.source + b - self.target) <= tol
                and abs(factor * self.source_size - self.target_size) <= tol)


def _anchor(entity):
    dxf = entity.dxf
    if entity.dxftype() == "LINE":
        midpoint = (dxf.start + dxf.end) / 2
        direction = dxf.end - dxf.start
        return complex(midpoint.x, midpoint.y), complex(direction.x, direction.y)
    return complex(dxf.center.x, dxf.center.y), dxf.radius


def _check_distinct_profiles(points, tol):
    # Equal distance profiles cannot independently identify a location under
    # a rotation or reflection. Do not break such ties by handle ordering.
    profiles = [sorted(abs(x - y) for y in points) for x in points]
    if any(values_close(s, t, 4 * tol) for s, t in combinations(profiles, 2)):
        raise _Pending("ambiguous_landmarks")


def _distribution(points, span, tol):
    """A narrow strip, a local cluster or a symmetric array is unreliable."""
    p, q = max(combinations(points, 2), key=lambda pair: abs(pair[1] - pair[0]))
    diameter = abs(q - p)
    if diameter < max(100 * tol, 0.35 * span):
        raise _Pending("insufficient_landmark_coverage")
    width = max(abs(((r - p) / (q - p)).imag) for r in points)
    if width < 0.05:
        raise _Pending("near_collinear_landmarks")
    _check_distinct_profiles(points, tol)
    return diameter / span


def _fit(candidates, spans, tol):
    """Find a unique, strong consensus for z_after = a * z_before + b."""
    minimum = max(4, math.ceil(0.75 * len(candidates)))
    if len(candidates) < minimum:
        raise _Pending("insufficient_landmarks")
    for points in ([c.source for c in candidates], [c.target for c in candidates]):
        if any(abs(p - q) <= 4 * tol for p, q in combinations(points, 2)):
            raise _Pending("ambiguous_landmarks")
    best = ()
    tied = False
    for p, q in combinations(candidates, 2):
        a = (q.target - p.target) / (q.source - p.source)
        b = p.target - a * p.source
        support = tuple(c for c in candidates if c.agrees(a, b, tol))
        if len(support) > len(best):
            best, tied = support, False
        elif len(support) == len(best) and support != best:
            tied = True
    if len(best) < minimum or tied:
        raise _Pending("low_or_conflicting_consensus")
    if len(best) < len(candidates):
        # Removing one edited hole can hide a symmetry in either drawing.
        # The inliers themselves are checked separately by _distribution.
        _check_distinct_profiles([c.source for c in candidates], tol)
        _check_distinct_profiles([c.target for c in candidates], tol)

    # Refit all inliers by centered least squares. Complex multiplication
    # permits a positive uniform scale and rotation but never a reflection.
    source = [c.source for c in best]
    target = [c.target for c in best]
    u, v = sum(source) / len(best), sum(target) / len(best)
    a = (sum((x - u).conjugate() * (y - v) for x, y in zip(source, target))
         / sum(abs(x - u) ** 2 for x in source))
    if all(y - x == target[0] - source[0] for x, y in zip(source, target)):
        a = 1 + 0j
    b = sum(y - a * x for x, y in zip(source, target)) / len(best)
    if not 0.01 <= abs(a) <= 100 or not all(c.agrees(a, b, tol) for c in best):
        raise _Pending("unstable_transform")
    coverage = min(_distribution(source, spans[0], tol), _distribution(target, spans[1], tol))
    if any(p != q and abs(a * p.source + b - q.target) <= tol
           for p in candidates for q in candidates):
        raise _Pending("conflicting_handles")
    errors = [abs(a * c.source + b - c.target) for c in best]
    landmarks = {
        "candidate_count": len(candidates), "inlier_count": len(best),
        "inlier_handles": [c.handle for c in best], "coverage": coverage,
        "rms_error": math.sqrt(sum(r * r for r in errors) / len(errors)),
        "max_error": max(errors), "tolerance": tol,
    }
    return a, b, landmarks


def _landmark_profiles(view):
    anchors = {h: _anchor(e) for h, e in view.entities.items() if e.dxftype() in {"CIRCLE", "ARC", "LINE"}}
    return {
        h: (view.entities[h].dxftype(), abs(size), sorted(abs(p - q) for k, (q, _) in anchors.items() if k != h))
        for h, (p, size) in anchors.items()
    }


def _compatible_profiles(source, target, tol):
    # A displaced hole can change one distance in each other landmark's
    # sorted profile. Count common distances including multiplicities.
    kind, size, left = source
    other_kind, other_size, right = target
    if kind != other_kind or abs(size - other_size) > tol:
        return False
    i = j = matches = 0
    while i < len(left) and j < len(right):
        if abs(left[i] - right[j]) <= 2 * tol:
            matches += 1
            i += 1
            j += 1
        elif left[i] < right[j]:
            i += 1
        else:
            j += 1
    return matches >= len(left) - 1


def _independent_pairs(before, after, tol):
    """Propose a rigid correspondence without relying on handle order."""
    source, target = _landmark_profiles(before), _landmark_profiles(after)
    if len(source) != len(target) or len(source) < 6:
        raise _Pending("insufficient_independent_landmarks")
    pairs = {}
    for h, profile in source.items():
        options = [k for k, other in target.items() if _compatible_profiles(profile, other, tol)]
        if len(options) > 1 or (options and options[0] in pairs.values()):
            raise _Pending("ambiguous_landmarks")
        if options:
            pairs[h] = options[0]
    unmatched = source.keys() - pairs.keys()
    if len(unmatched) > 1:
        raise _Pending("low_or_conflicting_consensus")
    if unmatched:
        h, = unmatched
        k, = target.keys() - set(pairs.values())
        if source[h][0] != target[k][0]:
            raise _Pending("handle_type_changed")
        # This last match still needs a proximity check after fitting.
        pairs[h] = k
    return pairs


def _check_independent_fit(candidates, landmarks, a, b, spans, tol):
    # An independent proposal is for a rigid move only. Never infer a
    # changed scale or pair a distant deletion and addition by elimination.
    if abs(abs(a) - 1) * max(spans) > 2 * tol or landmarks["inlier_count"] < len(candidates) - 1:
        raise _Pending("low_or_conflicting_consensus")
    if all(abs(a * p.source + b - p.source) <= tol for p in candidates):
        raise _Pending("handle_sets_differ")
    for p in candidates:
        if p.handle in landmarks["inlier_handles"]:
            continue
        gap = min(min(abs(p.source - q.source), abs(p.target - q.target)) for q in candidates if q != p)
        if (3 * abs(a * p.source + b - p.target) >= gap
                or 3 * abs(abs(p.source_size) - abs(p.target_size)) >= gap):
            raise _Pending("uncertain_local_correspondence")


def _project(view, matrix):
    # Both audit() and DIMENSION.transform() can mutate shared block contents.
    # Normalize the target by the identity matrix too: ezdxf writes optional
    # default extrusion / alignment / width tags when it transforms an entity.
    doc = deepcopy(view.doc)
    audit = doc.audit()
    if audit.has_errors or audit.has_fixes:
        raise _Pending("drawing_needs_repair")
    entities = {}
    for e in doc.modelspace():
        e.transform(matrix)
        entities[e.dxf.handle.upper()] = e
    return DrawingView(view.path, doc, entities, {h.upper(): t for h, t in snapshot_modelspace(doc).items()}, {})


def _residuals(before, after, matrix, comparison, tolerance, block_signature, pairs=None):
    predicted = _project(before, matrix)
    actual = _project(after, Matrix44())

    def unchanged(h, k):
        if pairs is None:
            tags_left, tags_right = predicted.snapshots[h], actual.snapshots[k]
        else:
            tags_left, tags_right = predicted.comparable_tags(h), actual.comparable_tags(k)
        return (values_close(tags_left, tags_right, tolerance)
                and values_close(block_signature(predicted.doc, predicted.entities[h], predicted.block_cache),
                                 block_signature(actual.doc, actual.entities[k], actual.block_cache), tolerance))

    if pairs is not None:
        # Independently corroborate the move with every non-landmark.
        # Refuse coincident or changed labels, outlines and dimensions.
        remaining = actual.entities.keys() - set(pairs.values())
        for h in sorted(predicted.entities.keys() - pairs.keys()):
            matches = [k for k in remaining if predicted.entities[h].dxftype() == actual.entities[k].dxftype()
                       and unchanged(h, k)]
            if len(matches) != 1 or matches[0] in pairs.values():
                raise _Pending("unverified_projected_geometry")
            pairs[h] = matches[0]
    changes = []
    for h in sorted(before.entities):
        k = pairs[h] if pairs is not None else h
        if unchanged(h, k):
            continue
        left, right = predicted.entities[h], actual.entities[k]
        expected, observed = _details(left), _details(right)
        categories = _categories(expected, observed, tolerance)
        if pairs is not None:
            # On a new handle, a local edit should be a single circle move
            # or radius change. Check all the other tags too (e.g. colour,
            # extrusion, XDATA), even if the summary fields look identical.
            allowed = {10, 20} if categories == ["position"] else {40} if categories == ["radius"] else set()
            if changes or left.dxftype() != "CIRCLE" or not allowed or not values_close(
                [t for t in predicted.comparable_tags(h) if t[0] not in allowed],
                [t for t in actual.comparable_tags(k) if t[0] not in allowed], tolerance,
            ):
                raise _Pending("unverified_projected_geometry")
        item = {
            "status": "modified", "handle": h, "categories": categories,
            "before": _details(before.entities[h]), "registered_before": expected, "after": observed,
        }
        if "position" in expected and "position" in observed:
            dx, dy, _ = (y - x for x, y in zip(expected["position"], observed["position"]))
            item.update(delta=[dx, dy], distance=math.hypot(dx, dy))
        changes.append(item)
    # Layout and table changes have no model-space transform. Always retain them.
    count = len(changes) + comparison["summary"]["structural"]
    changes.extend({"status": "structural", **item} for item in comparison["structural_changes"])
    return count, changes[:_DETAIL_LIMIT]


def estimate_registration(
    before: DrawingView, after: DrawingView, comparison: dict, *, tolerance: float, block_signature,
) -> dict[str, Any]:
    """Return optional evidence only. An unavailable fit must preserve the raw diff."""
    try:
        if comparison["status"] != "compared":
            raise _Pending("unverified_comparison")
        if not 1 <= before.doc.units <= 24 or before.doc.units != after.doc.units:
            raise _Pending("unknown_or_different_units")
        differing = before.entities.keys() != after.entities.keys()
        if differing and (
            len(before.entities) != len(after.entities) or before.entities.keys() & after.entities.keys()
            or comparison["summary"]["reidentified"]
        ):
            raise _Pending("handle_sets_differ")
        spans = _check_drawing(before), _check_drawing(after)
        pairs = _independent_pairs(before, after, tolerance) if differing else None
        candidates = []
        for h in sorted(pairs if pairs is not None else before.entities):
            left, right = before.entities[h], after.entities[pairs[h] if pairs is not None else h]
            if left.dxftype() != right.dxftype():
                raise _Pending("handle_type_changed")
            if left.dxftype() in {"CIRCLE", "ARC", "LINE"}:
                p, s = _anchor(left)
                q, t = _anchor(right)
                if min(abs(s), abs(t)) > tolerance:
                    candidates.append(_Landmark(h, p, q, s, t))
        a, b, landmarks = _fit(candidates, spans, tolerance)
        if pairs is not None:
            _check_independent_fit(candidates, landmarks, a, b, spans, tolerance)
        angle = math.atan2(a.imag, a.real)
        matrix = Matrix44.chain(Matrix44.scale(abs(a)), Matrix44.z_rotate(angle),
                                Matrix44.translate(b.real, b.imag, 0))
        count, changes = _residuals(before, after, matrix, comparison, tolerance, block_signature, pairs)
        identity = {"method": "same_handle_similarity"}
        if pairs is not None:
            identity = {
                "method": "rigid_geometry_candidates", "manual_confirmation_required": True,
                "handle_pairs": [{"before_handle": h, "after_handle": pairs[h]} for h in sorted(pairs)],
            }
        return {
            "status": "estimated", **identity, "applied": False,
            "transform": {"scale": abs(a), "rotation_deg": math.degrees(angle),
                          "translation": [b.real, b.imag]},
            "landmarks": landmarks, "residual_count": count, "residual_changes": changes,
            "truncated": count > len(changes) or any(
                item.get("truncated") or any(isinstance(v, dict) and v.get("truncated") for v in item.values())
                for item in changes
            ),
        }
    except _Pending as exc:
        return {"status": "pending_confirmation", "reason": str(exc)}
