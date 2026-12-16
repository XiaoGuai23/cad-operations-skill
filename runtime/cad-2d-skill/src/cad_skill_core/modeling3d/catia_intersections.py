"""Recover missing 3D intersection carriers from two solved CATIA surfaces.

Only supported analytic pairs with a unique bounded branch are eligible. The
original vertices, face rings and procedural definitions are never rewritten.
A polynomial spline approximates the solved locus for the pinned STEP writer.
"""

from __future__ import annotations

from collections import Counter
from functools import lru_cache
import math

import numpy as np

from .catia_topology import NativeTopology, axis, frame, require, sense, xyz

_FIT_MM = 2e-7
_ENDPOINT_MM = 2e-5
_ANGLE = 1e-5
_MAX_CURVES = 256
_DEGREE = 5


def _basis(parameters, knots):
    """Cox-de Boor basis on a clamped, non-periodic knot vector."""
    t = parameters[:, None]
    weights = ((t >= knots[:-1]) & (t < knots[1:])).astype(float)
    for degree in range(1, _DEGREE + 1):
        left = knots[degree:-1] - knots[:-degree-1]
        right = knots[degree+1:] - knots[1:-degree]
        weights = ((t - knots[:-degree-1]) / np.where(left == 0, 1, left) * weights[:, :-1]
                   + (knots[degree+1:] - t) / np.where(right == 0, 1, right) * weights[:, 1:])
    weights[parameters == 1, -1] = 1
    return weights


@lru_cache(maxsize=6)
def _grid(size):
    # Only dimensionless basis matrices are shared. No job geometry is cached.
    samples = np.linspace(0., 1., size)
    knots = np.r_[np.zeros(6), samples[3:-3], np.ones(6)]
    checks = np.linspace(0., 1., 8 * (size - 1) + 1)
    return samples, knots, _basis(samples, knots), checks, _basis(checks, knots)


def _fit(evaluate, interval):
    low, high = interval
    require(math.isfinite(low) and math.isfinite(high) and 0 < high - low < 1e7)
    for size in (13, 21, 33, 49, 73, 109):
        samples, knots, basis, checks, verification = _grid(size)
        poles = np.linalg.solve(basis, evaluate(samples))
        error = float(np.max(np.linalg.norm(verification @ poles - evaluate(checks), axis=1)))
        if error <= _FIT_MM:
            mapped = low + (high - low) * knots
            mapped[-6:] = high
            require(np.all(np.diff(mapped[5:-5]) > 0))
            return {
                "kind": "nurbs", "degree": _DEGREE, "knots": mapped.tolist(), "periodic": False,
                "poles": {"kind": "polynomial", "points": [dict(zip("xyz", p)) for p in poles.tolist()]},
            }, error
    raise ValueError("No stable spline for native intersection")


def _delta(a, b):
    return (b - a + math.pi) % math.tau - math.pi


def _sweep(topo, face, use, local, angles, other):
    """Determine a unique angular interval using directed generator seams.

    Positive meridians bound the upper end of the face's azimuth interval.
    A pair of antipodal endpoints by itself does not fix a semicircle.
    """
    surface = topo.surface(face)
    sweep = _delta(*angles)
    require(abs(sweep) > _ANGLE)
    if surface["kind"] == "cone" and other["kind"] == "plane":
        # For a plane parallel to the cone axis, the positive nappe
        # restricts the locus to one open half-turn. A general plane
        # through a cone could admit both the short and long arcs.
        require(abs(axis(surface["axis"]) @ axis(other["normal"])) < 1e-10)
        require(abs(sweep) < math.pi - _ANGLE)
        return sweep
    seams = []
    for coedge, edge in topo.ring(use["owner_loop"]):
        if topo.curve(edge)["kind"] != "line":
            continue
        points = local(topo.endpoints(edge))
        theta = np.arctan2(points[:, 1], points[:, 0])
        dz = points[1, 2] - points[0, 2]
        if abs(_delta(*theta)) < _ANGLE and abs(dz) > _ENDPOINT_MM:
            direction = np.sign(dz) * sense(face) * sense(coedge)
            seams.append((theta[0], direction))
    require(seams)
    winding = topo.winding(use["owner_loop"])
    candidates = []
    for arc in (sweep, sweep - math.copysign(math.tau, sweep)):
        if abs(arc) > math.pi + _ANGLE:
            continue
        # The whole angular interval must remain within the patch, even
        # when both endpoints lie on its seam. Reject conflicting evidence.
        mid = angles[0] + arc / 2
        if all(-_ANGLE <= _delta(mid, theta) * direction * winding - abs(arc) / 2
               for theta, direction in seams):
            candidates.append(arc)
    answer, = candidates
    return answer


def _slope(cone):
    require(cone["radius"] == 0 and cone["ratio"] == 1 and 0 < cone["half_angle"] < math.pi / 2)
    return math.tan(cone["half_angle"])


def _rulings(topo, primary, pts, other):
    face, use = primary
    surface = topo.surface(face)
    transform, origin = frame(surface), xyz(surface["origin"])

    def local(values):
        return (values - origin) @ transform

    ends = local(pts)
    require(min(np.linalg.norm(ends[:, :2], axis=1)) > _ENDPOINT_MM)
    angles = np.arctan2(ends[:, 1], ends[:, 0])
    sweep = _sweep(topo, face, use, local, angles, other)

    def lines(t):
        u = angles[0] + sweep * t
        radial = np.cos(u)[:, None] * transform[:, 0] + np.sin(u)[:, None] * transform[:, 1]
        if surface["kind"] == "cone":
            return np.broadcast_to(origin, radial.shape), transform[:, 2] + _slope(surface) * radial
        require(surface["kind"] == "cylinder" and surface["radius"] > 0)
        return origin + surface["radius"] * radial, np.broadcast_to(transform[:, 2], radial.shape)

    return lines


def _dot(a, b):
    return np.sum(a * b, axis=1)


def _intersection(lines, surface, pts, tolerance):
    """Intersect the generators with a quadric or a parallel-axis ring torus."""
    kind = surface["kind"]
    if kind == "plane":
        normal, origin = axis(surface["normal"]), xyz(surface["origin"])

        def section(t):
            base, directions = lines(t)
            denominator = directions @ normal
            require(np.min(abs(denominator)) > 1e-8)
            heights = ((origin - base) @ normal) / denominator
            require(np.min(heights) > 0)
            return base + heights[:, None] * directions

        return section

    center = xyz(surface["center"] if kind in {"torus", "sphere"} else surface["origin"])

    def solve(t, sign):
        base, directions = lines(t)
        offset = base - center
        if kind == "torus":
            z = axis(surface["axis"])
            require(np.max(np.linalg.norm(np.cross(directions, z), axis=1)) < 1e-10)
            axial = _dot(offset, directions)
            radius = np.linalg.norm(offset - axial[:, None] * directions, axis=1)
            major, minor = surface["major_radius"], surface["minor_radius"]
            require(major > minor > 0)
            half, leading, discriminant = axial, 1., minor**2 - (radius - major)**2
        else:
            leading = _dot(directions, directions)
            half = _dot(offset, directions)
            constant = _dot(offset, offset) - surface["radius"]**2
            if kind != "sphere":
                z = axis(surface["axis"])
                factor = 1.0 if kind == "cylinder" else 1.0 + _slope(surface)**2
                proj, origin = directions @ z, offset @ z
                leading -= factor * proj**2
                half -= factor * proj * origin
                constant -= factor * origin**2
            require(np.min(abs(leading)) > 1e-9)
            discriminant = half**2 - leading * constant
        # A tangent at one extreme is allowed when the opposite vertex
        # uniquely selects the branch. Interior tangencies are ambiguous.
        require(np.min(discriminant) >= -1e-10)
        require(np.all(discriminant[(t > 0) & (t < 1)] > 1e-10))
        distance = (sign * np.sqrt(np.maximum(discriminant, 0)) - half) / leading
        return base + distance[:, None] * directions

    ends = np.array([0., 1.])
    selected, = [sign for sign in (-1, 1)
                 if np.max(np.linalg.norm(solve(ends, sign) - pts, axis=1)) <= tolerance]

    def section(t):
        result = solve(t, selected)
        if kind == "cone":
            require(np.min((result - center) @ axis(surface["axis"])) > 0)
        return result

    return section


def _ring_section(torus, plane, pts, witness):
    normal, z = axis(plane["normal"]), axis(torus["axis"])
    require(abs(normal @ z) < 1e-10)
    major, minor = torus["major_radius"], torus["minor_radius"]
    require(major > minor > 0)
    center = xyz(torus["center"])
    distance = (xyz(plane["origin"]) - center) @ normal
    foot = center + distance * normal
    span = np.cross(z, normal)
    along, heights = (pts - foot) @ span, (pts - foot) @ z
    signs = heights if witness is None else (witness - foot) @ z
    sign, = set(np.sign(signs[abs(signs) > _ENDPOINT_MM]))
    # At the outer equator the height is a square root in the chord
    # parameter. Resolve its endpoint exactly, then use a smooth parameter.
    tip = abs(heights) <= _ENDPOINT_MM
    if np.any(tip):
        require(abs(distance) < major + minor)
        along[tip] = np.sign(along[tip]) * math.sqrt((major + minor)**2 - distance**2)
    require(abs(along[0] - along[1]) > _ENDPOINT_MM)
    if witness is not None:
        progress = (witness - foot) @ span
        require(np.min(np.diff(progress) * np.sign(along[1] - along[0])) >= -_ENDPOINT_MM)

    def evaluate(t):
        if all(tip):
            t = (1 - np.cos(math.pi * t)) / 2
        elif tip[0]:
            t = t**2
        elif tip[1]:
            t = t * (2 - t)
        length = along[0] + (along[1] - along[0]) * t
        square = minor**2 - (np.hypot(distance, length) - major)**2
        require(np.min(square) >= -1e-10 and np.all(square[(t > 0) & (t < 1)] > 0))
        return foot + length[:, None] * span + (sign * np.sqrt(np.maximum(0, square)))[:, None] * z

    return evaluate


def _torus_witness(topo, context, pair, pts):
    # The CADIR surface-curve representation stores independent quintic
    # Bezier spans (multiplicity 6). Evaluate the original UV in radians,
    # including turns past 2*pi. It must prove the same branch in 3D.
    side, = [s for s in context["sides"] if s]
    a, b = (topo.surface(face) for face, _ in pair)
    torus, other = (a, b) if a["kind"] == "torus" else (b, a)
    require(torus["kind"] == "torus" and topo.surfaces[side["surface"]]["geometry"]["value"] == torus)
    uv = side["pcurve"]["geometry"]
    require(uv["kind"] == "nurbs" and uv["degree"] == 5 and uv["periodic"] is False)
    require(uv["poles"]["kind"] == "polynomial" and 6 <= len(uv["poles"]["points"]) <= 1536)
    require(len(uv["knots"]) == len(uv["poles"]["points"]) + 6)
    knots = np.asarray(uv["knots"], dtype=float).reshape(-1, 6)
    require(np.all(knots == knots[:, :1]) and np.min(np.diff(knots[:, 0])) > 0)
    require([knots[0, 0], knots[-1, 0]] == context["parameter_range"])
    poles = np.array([(p["u"], p["v"]) for p in uv["poles"]["points"]], dtype=float).reshape(-1, 6, 2)
    require(len(poles) == len(knots) - 1)
    t = np.linspace(0., 1., 17)
    bernstein = np.stack([math.comb(5, j) * t**j * (1 - t)**(5 - j) for j in range(6)], axis=1)
    u, v = (bernstein @ poles).reshape(-1, 2).T
    radius = torus["major_radius"] + torus["minor_radius"] * np.cos(v)
    local = np.array([radius * np.cos(u), radius * np.sin(u), torus["minor_radius"] * np.sin(v)])
    points = xyz(torus["center"]) + local.T @ frame(torus).T
    require(np.max(np.linalg.norm(points[[0, -1]] - pts, axis=1)) <= _ENDPOINT_MM)
    require(np.all(np.linalg.norm(points[16:-1:17] - points[17::17], axis=1) < _ENDPOINT_MM))
    relative = points - xyz(other["origin"])
    if other["kind"] == "plane":
        deviation = relative @ axis(other["normal"])
    else:
        require(other["kind"] == "cylinder")
        deviation = np.linalg.norm(np.cross(relative, axis(other["axis"])), axis=1) - other["radius"]
    require(np.max(abs(deviation)) < _ENDPOINT_MM)
    return points


def _section(topo, edge, definition, tolerance):
    pair = topo.sides[edge["id"]]
    pts = topo.endpoints(edge)
    require(np.linalg.norm(pts[0] - pts[1]) > 10 * tolerance)
    interval = edge["carrier"]["param_range"]
    witness = None
    if definition["kind"] == "intersection":
        context = definition["context"]
        require(len(context["sides"]) == 2 and all(set(s) == {"surface"} for s in context["sides"])
                and {s["surface"] for s in context["sides"]}
                == {f["surface"] for f, _ in pair})
    else:
        require(definition["kind"] == "surface_curve" and definition["family"]["kind"] == "parametric")
        context = definition["family"]["context"]
        witness = _torus_witness(topo, context, pair, pts)
    require(context["parameter_range"] == interval)
    ordinary, other = pair
    a, b = topo.surface(ordinary[0]), topo.surface(other[0])
    kinds = tuple(sorted((a["kind"], b["kind"])))
    if kinds == ("plane", "torus"):
        torus, plane = (a, b) if a["kind"] == "torus" else (b, a)
        evaluate = _ring_section(torus, plane, pts, witness)
    else:
        require(kinds in {("cylinder", "cylinder"), ("cylinder", "sphere"), ("cylinder", "torus"),
                          ("cone", "plane"), ("cone", "cylinder")})
        if a["kind"] not in {"cone", "cylinder"} or b["kind"] == "cylinder" and (
            a["kind"] == "cone" or a["radius"] > b["radius"]
        ):
            a, b, ordinary = b, a, other
        if b["kind"] == "cone":
            local = (pts - xyz(a["origin"])) @ frame(a)
            if abs(_delta(*np.arctan2(local[:, 1], local[:, 0]))) < _ANGLE:
                ordinary, = [side for side in pair if topo.surface(side[0])["kind"] == "cone"]
                a, b = b, a
        lines = _rulings(topo, ordinary, pts, b)
        evaluate = _intersection(lines, b, pts, tolerance)
        if witness is not None:
            # Half-turns need an independent branch check, even if both
            # possible solids have positive volume and valid face counts.
            transform = frame(a)
            center = xyz(a["origin"])

            def angle(points):
                local = (points - center) @ transform
                return np.arctan2(local[:, 1], local[:, 0])

            span = np.unwrap(angle(witness))
            arc = np.unwrap(angle(evaluate(np.linspace(0., 1., 9))))
            require(abs((span[-1] - span[0]) - (arc[-1] - arc[0])) < 1e-4)
            require(np.min(np.diff(span) * np.sign(arc[-1] - arc[0])) > -1e-4)
    endpoint_error = float(np.max(np.linalg.norm(evaluate(np.array([0., 1.])) - pts, axis=1)))
    require(endpoint_error <= tolerance)
    return evaluate, "-".join(kinds), endpoint_error, witness is not None


def recover_intersections(topo: NativeTopology, procedures: list, limits: dict | None = None) -> dict:
    """Update only the unresolved carriers, and only after the entire batch succeeds."""
    missing = {k for k, item in topo.curves.items() if item["geometry"]["value"]["kind"] == "unknown"}
    require(0 < len(missing) <= _MAX_CURVES)
    definitions = {item["curve"]: item["definition"] for item in procedures}
    require(len(definitions) == len(procedures) and missing <= definitions.keys())
    replacements, pairs = {}, Counter()
    uv_count = extended = 0
    max_fit = max_endpoint = 0.
    with np.errstate(over="raise", invalid="raise", divide="raise"):
        for edge in topo.edges.values():
            key = edge["carrier"]["curve"]
            if key not in missing:
                continue
            require(key not in replacements)
            require(topo.curve(edge)["record"] == "catia:payload:unknown#brep-stream")
            limit = min(2e-4, (limits or {}).get(edge["id"], _ENDPOINT_MM))
            evaluate, pair, endpoint, has_uv = _section(topo, edge, definitions[key], limit)
            replacements[key], error = _fit(evaluate, edge["carrier"]["param_range"])
            pairs[pair] += 1
            uv_count += int(has_uv)
            extended += int(endpoint > _ENDPOINT_MM)
            max_endpoint = max(max_endpoint, endpoint)
            max_fit = max(max_fit, error)
    require(missing == replacements.keys())
    for key, spline in replacements.items():
        topo.curves[key]["geometry"]["value"] = spline
    return {
        "method": "native_surface_intersections", "resolved_carriers": len(replacements),
        "shell_winding_inferences": topo.shell_inferences,
        "surface_pairs": dict(pairs), "verified_uv_curves": uv_count, "sampled_fit_max_mm": max_fit,
        "endpoint_max_mm": max_endpoint, "native_trim_tolerance_used": extended, "approximate": True,
    }
