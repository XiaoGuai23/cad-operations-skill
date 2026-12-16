"""Bind rolling-ball constructions using both native contact curves.

This route is limited to constant-radius continuations with complete quintic
station jets. No face, boundary, edge or vertex is created or removed.
"""

from __future__ import annotations

from collections import Counter, defaultdict
import math
import struct

import numpy as np

from .catia_auxiliary import _UNRESOLVED
from .catia_topology import NativeTopology, frame, require, xyz

_DEGREE = 10
_FIT_MM = 2e-7
_EDGE_MM = 2e-5
_SAMPLES = (1 - np.cos(np.linspace(0., math.pi, _DEGREE + 1))) / 2
_CHECKS = np.linspace(0., 1., 71)


def _basis(t, degree):
    return np.stack([math.comb(degree, k) * t**k * (1 - t)**(degree - k)
                     for k in range(degree + 1)], axis=-1)


def _spans(knots, values, first, second):
    """Quintic Hermite data to independent Bezier spans."""
    h = np.diff(knots)[:, None]
    require(np.all(h > 0) and np.isfinite(h).all())
    poles = np.stack([
        values[:-1],
        values[:-1] + h * first[:-1] / 5,
        values[:-1] + 2 * h * first[:-1] / 5 + h**2 * second[:-1] / 20,
        values[1:] - 2 * h * first[1:] / 5 + h**2 * second[1:] / 20,
        values[1:] - h * first[1:] / 5,
        values[1:],
    ], axis=1)
    require(np.isfinite(poles).all())
    return poles


def _evaluate(knots, poles, t):
    require(np.min(t) >= knots[0] and np.max(t) <= knots[-1])
    i = np.minimum(np.searchsorted(knots, t, side="right") - 1, len(knots) - 2)
    weights = _basis((t - knots[i]) / (knots[i + 1] - knots[i]), 5)
    return (weights[..., None] * poles[i]).sum(axis=-2)


def _knot_vector(cuts):
    return [float(cuts[0]), *np.repeat(cuts, _DEGREE).tolist(), float(cuts[-1])]


def _coord(v):
    return dict(zip("xyz", v.tolist()))


def _distance(a, b):
    return float(np.max(np.linalg.norm(a - b, axis=-1)))


def _station(site):
    return [*xyz(site["first_limit"]), *xyz(site["second_limit"]), *xyz(site["center"]), site["angle"]]


class _Jet:
    def __init__(self, definition: dict, packet: dict, *, allow_collapsed_tip: bool = False):
        stations = definition["stations"]
        count = len(stations)
        require(definition["kind"] == "rolling_ball_jet" and definition["degree"] == 5)
        require(2 <= count <= 16 and count == packet["site_count"] and packet["scalar_jet"]["kind"] == "absent")
        require(all(s["multiplicity"] == 6 for s in stations))
        self.knots = np.asarray([s["knot"] for s in stations], dtype=float)
        self.offset = packet["frame"]["byte_offset"]
        self.radius, = struct.unpack("<d", struct.pack("<Q", packet["reference_scalar_bits"]))
        require(0 < self.radius < 1e6 and packet["reference_scalar_bits"] == packet["reference_scalar_repeat_bits"])
        for key, expected in (("current_u_bits", self.knots[[0, -1]]), ("current_v_bits", [0., self.radius])):
            require(np.array_equal(np.asarray(packet[key], dtype="<u8").view("<f8"), expected))
        sites = [s["site"] for s in stations]
        data = np.array([[_station(s[k] if k else s) for s in sites]
                         for k in (None, "first_derivative", "second_derivative")], dtype=float)
        payload = bytes.fromhex(packet["frame"]["payload"])
        raw = np.frombuffer(payload, dtype="<f8", offset=4, count=31 * count)
        require(np.array_equal(self.knots, raw[:count]) and np.array_equal(data.ravel(), raw[count:]))
        self.poles = _spans(self.knots, *data)
        a = data[0, :, :3] - data[0, :, 6:9]
        b = data[0, :, 3:6] - data[0, :, 6:9]
        for side in (a, b):
            require(np.max(abs(np.linalg.norm(side, axis=1) - self.radius)) < 1e-9)
        require(np.max(abs((a * b).sum(axis=1) / self.radius**2 - np.cos(data[0, :, 9]))) < 1e-9)
        angles = self.poles[..., 9]
        if allow_collapsed_tip and (angles[0, 0] == 0 or angles[-1, -1] == 0):
            # An unused continuation can end with two coincident contacts.
            # The caller must prove the trim excludes this entire span.
            require(len(angles) >= 2 and (angles[0, 0] == 0) != (angles[-1, -1] == 0))
            tip = 0 if angles[0, 0] == 0 else -1
            require(np.linalg.norm(a[tip] - b[tip]) < 1e-9)
            require(np.all(angles >= 0) and np.all(angles < math.pi - 0.01))
        else:
            require(np.all((angles > 0.01) & (angles < math.pi - 0.01)))

    def evaluate(self, uv):
        data = _evaluate(self.knots, self.poles, uv[..., 0])
        c, angle = data[..., 6:9], data[..., 9:10]
        a, b = data[..., :3] - c, data[..., 3:6] - c
        w = uv[..., 1:2] / self.radius
        return c + (a * np.sin((1 - w) * angle) + b * np.sin(w * angle)) / np.sin(angle)

    def limits(self, curves):
        # Both independent contact curves must also occur as standard
        # boundary curves with the exact same poles, degree and knot vector.
        result = []
        for i in (0, 1):
            key = f"catia:rolling-ball:limit#{self.offset}:{i}"
            value = curves[key]["geometry"]["value"]
            require(value["kind"] == "nurbs" and value["degree"] == 5 and not value["periodic"])
            require(value["poles"]["kind"] == "polynomial" and value["knots"] == np.repeat(self.knots, 6).tolist())
            pts = [xyz(p) for p in value["poles"]["points"]]
            require(np.array_equal(pts, self.poles[:, :, 3 * i:3 * i + 3].reshape(-1, 3)))
            linked, = [k for k, v in curves.items() if k.startswith("catia:standard:curve#")
                       and v["geometry"]["value"] == value]
            result.append(linked)
        return set(result)

    def surface(self):
        inverse = np.linalg.inv(_basis(_SAMPLES, _DEGREE))
        check = _basis(_CHECKS, _DEGREE)
        poles, error = [], 0.
        for low, high in zip(self.knots, self.knots[1:]):
            def grid(t):
                u = low + (high - low) * t
                return self.evaluate(np.stack(np.meshgrid(u, self.radius * t, indexing="ij"), axis=-1))

            block = np.einsum("ij,jkd,lk->ild", inverse, grid(_SAMPLES), inverse)
            if poles:
                require(_distance(poles[-1], block[0]) < 1e-10)
                block[0] = poles[-1]
            error = max(error, _distance(np.einsum("ij,jkd,lk->ild", check, block, check), grid(_CHECKS)))
            require(error <= _FIT_MM)
            poles.extend(block[1:] if poles else block)
        return {"kind": "nurbs", "u_degree": _DEGREE, "v_degree": _DEGREE,
                "u_knots": _knot_vector(self.knots), "v_knots": _knot_vector([0., self.radius]),
                "poles": {"kind": "polynomial", "rows": [[_coord(p) for p in row] for row in poles]},
                "normal_reversed": False, "u_periodic": False, "v_periodic": False}, error


def _cylinder(uv, surface):
    u, v = uv.T
    r = surface["radius"]
    require(0 < r < 1e6)
    local = np.stack([r * np.cos(u / r), r * np.sin(u / r), v], axis=1)
    return xyz(surface["origin"]) + local @ frame(surface).T


def _trim_lift(surface, uv):
    if not isinstance(surface, _Jet):
        return _cylinder(uv, surface)
    return surface.evaluate(uv)


def _supported(points, other):
    if isinstance(other, _Jet):
        return points
    if other["kind"] == "cylinder":
        # Resolve the radial discrepancy on the analytic cylinder. Bound the
        # distance to the original ball trim, keeping all original vertices.
        delta = points - xyz(other["origin"])
        z = frame(other)[:, 2]
        radial = delta - np.outer(delta @ z, z)
        scale = other["radius"] / np.linalg.norm(radial, axis=1)
        projected = points + radial * (scale - 1)[:, None]
        require(_distance(points, projected) < _EDGE_MM)
        return projected
    require(other["kind"] == "torus")
    local = (points - xyz(other["center"])) @ frame(other)
    rr = np.linalg.norm(local[:, :2], axis=1)
    residual = np.hypot(rr - other["major_radius"], local[:, 2]) - other["minor_radius"]
    require(np.max(abs(residual)) < _EDGE_MM)
    return points


def _trim_matches(records, s, other, target):
    for p in records:
        if p["degree"] != 5 or p["extrapolation_sites"] or p["family"] not in ("a", "b"):
            continue
        knots = np.array(p["knots"], dtype=float)
        require(2 <= len(knots) <= 128)
        if p["range"] != [0., knots[-1]] or knots[0] != 0:
            continue
        points = np.array(p["points"], dtype=float)
        require(points.shape == (len(knots), 2))
        if isinstance(s, _Jet) and (min(points[:, 0]) < s.knots[0] or max(points[:, 0]) > s.knots[-1]
                                    or min(points[:, 1]) < -_EDGE_MM or max(points[:, 1]) > s.radius + _EDGE_MM):
            continue
        ends = _trim_lift(s, points[[0, -1]])
        # A projection to the support may account for at most one further
        # fit residual. Only use projected endpoints for the final check.
        if min(_distance(ends, target), _distance(ends[::-1], target)) > 2 * _EDGE_MM:
            continue
        ends = _supported(ends, other)
        for reverse in (False, True):
            error = _distance(ends[::-1] if reverse else ends, target)
            if error <= _EDGE_MM:
                yield p, reverse, error


def _lift_curve(match, surface, other):
    record, reverse, _ = match
    u = np.asarray(record["knots"], dtype=float)
    blocks = [np.asarray(record[k], dtype=float) for k in ("points", "first_derivatives", "second_derivatives")]
    require(all(b.shape == (len(u), 2) for b in blocks))
    poles = _spans(u, *blocks)
    cuts = u / u[-1]
    if reverse:
        cuts = 1 - cuts[::-1]

    def evaluate(t):
        uv = _evaluate(u, poles, (1 - t if reverse else t) * u[-1])
        if isinstance(surface, _Jet):
            require(min(uv[:, 1]) >= -_EDGE_MM and max(uv[:, 1]) <= surface.radius + _EDGE_MM)
        return _supported(_trim_lift(surface, uv), other)

    return cuts, evaluate


def _fit_curve(cuts, evaluate):
    poles, error = [], 0.
    inverse, basis = np.linalg.inv(_basis(_SAMPLES, _DEGREE)), _basis(_CHECKS, _DEGREE)
    for low, high in zip(cuts, cuts[1:]):
        require(low < high)
        block = inverse @ evaluate(low + (high - low) * _SAMPLES)
        if poles:
            require(_distance(poles[-1], block[0]) < 1e-10)
            block[0] = poles[-1]
        error = max(error, _distance(basis @ block, evaluate(low + (high - low) * _CHECKS)))
        require(error <= _FIT_MM)
        poles.extend(block[1:] if poles else block)
    return {"kind": "nurbs", "degree": _DEGREE, "knots": _knot_vector(cuts), "periodic": False,
            "poles": {"kind": "polynomial", "points": [_coord(p) for p in poles]}}, error


def _resolve_curve(topo, edge, jets, records, consumed):
    sides = [jets.get(face["surface"], topo.surface(face)) for face, _ in topo.sides[edge["id"]]]
    if not isinstance(sides[0], _Jet):
        if isinstance(sides[1], _Jet) or sides[0]["kind"] == "torus":
            sides.reverse()
    first, second = sides
    target = topo.endpoints(edge)
    require(edge["carrier"]["param_range"] == [0., 1.] and np.linalg.norm(target[0] - target[1]) > _EDGE_MM)
    paired = isinstance(second, _Jet)
    if paired:
        # Repeated features can reuse local trim coordinates. Require both
        # charts together in the native continuation block for this pair.
        lower = max(first.offset, second.offset)
        upper = min((j.offset for j in jets.values() if j.offset > lower), default=math.inf)
        records = [r for r in records if lower < r["byte_offset"] < upper]
    elif not isinstance(first, _Jet):
        require(first["kind"] == "cylinder" and second["kind"] == "torus")
    match, = _trim_matches(records, first, second, target)
    require(match[0]["id"] not in consumed)
    consumed.add(match[0]["id"])
    cuts, evaluate = _lift_curve(match, first, second)
    if paired:
        mate, = _trim_matches(records, second, first, target)
        require(mate[0]["id"] not in consumed and mate[0]["range"] == match[0]["range"])
        consumed.add(mate[0]["id"])
        cuts2, other = _lift_curve(mate, second, first)
        check = np.linspace(0., 1., 513)
        require(_distance(evaluate(check), other(check)) < _EDGE_MM)
        if mate[2] < match[2]:
            cuts, evaluate = cuts2, other
    require(_distance(evaluate(np.array([0., 1.])), target) <= _EDGE_MM)
    return _fit_curve(cuts, evaluate)


def _reported(ids):
    text = ", ".join(sorted(ids)[:8])
    return text + (f" and {len(ids) - 8} more" if len(ids) > 8 else "")


def _check_diagnostics(report, surfaces, boundary):
    from .catia_input import _HISTORY_ONLY

    expected = (f"The transferred model retains {len(boundary)} unresolved curve carriers and "
                f"{len(surfaces)} unresolved surface carriers without exact procedural constructions. "
                f"Curve carriers: {_reported(boundary)}. Surface carriers: {_reported(surfaces)}.")
    tags, summaries = [], []
    for item in report["decode_report"]["losses"]:
        if item["severity"] in ("warning", "info"):
            continue
        code = item["code"]["value"]
        require(item["severity"] == "blocking" and code["namespace"] == "catia")
        if code["code"] in _HISTORY_ONLY:
            continue
        require(code["code"] == "geometry.unresolved-carriers" and code["kind"] == "geometry_not_transferred")
        match = _UNRESOLVED.fullmatch(item["message"])
        if match:
            tags.append(f"cgm-carrier:{int(match.group(1), 16):06x}")
        else:
            summaries.append(item["message"])
    require(summaries == [expected])
    require(len(set(tags)) == len(tags) and Counter(tags) == Counter(s["source_object"]["object_id"]
                                                                   for s in surfaces.values()))


def _repair(model: dict, report: dict):
    source = model["geometry"]
    native = model["native"]["catia"]
    counts = report["check_report"]["entity_counts"].copy()
    definitions = source["procedural_surfaces"]
    packets = native["consolidated_rolling_ball_continuations"]
    require(0 < len(definitions) == len(packets) == counts["procedural_surfaces"] <= 32)
    surfaces = {s["id"]: s for s in source["surfaces"]}
    require(len(surfaces) == counts["surfaces"] == len(source["surfaces"]))
    unknown = {k: s for k, s in surfaces.items() if s["geometry"]["value"].get("kind") == "unknown"}
    unbound = {k: s for k, s in surfaces.items() if s["geometry"]["kind"] == "procedural"}
    require(len(unknown) == len(unbound) == len(definitions))
    require(all(s["source_object"]["format"] == "catia" and not s["source_object"]["instance_path"]
                for s in unknown.values()))
    faces = {f["surface"]: f for f in source["faces"]}
    require(len(faces) == len(source["faces"]) and faces.keys() == surfaces.keys() - unbound.keys())
    by_edge = {e["id"]: e["carrier"]["curve"] for e in source["edges"]}
    by_loop = {f["loops"]["outer"]: k for k, f in faces.items() if k in unknown}
    require(len(by_loop) == len(unknown) and all(not faces[k]["loops"]["inner"] for k in unknown))
    boundaries = defaultdict(set)
    for use in source["coedges"]:
        if use["owner_loop"] in by_loop:
            boundaries[by_loop[use["owner_loop"]]].add(by_edge[use["edge"]])
    boundary = set().union(*boundaries.values())
    _check_diagnostics(report, unknown, boundary)
    curves = {c["id"]: c for c in source["curves"]}
    jets, linked, rebound, errors = {}, {}, [], []
    for definition in definitions:
        key = definition["surface"]
        require(key not in linked and unbound[key]["geometry"]["value"]["construction"] == definition["id"])
        stations = definition["definition"]["stations"]
        limits = [stations[0]["knot"], stations[-1]["knot"]]
        packet, = [p for p in packets if np.array_equal(
            np.asarray(p["current_u_bits"], dtype="<u8").view("<f8"), limits)]
        jet = _Jet(definition["definition"], packet)
        pair = jet.limits(curves)
        sid, = [s for s, names in boundaries.items() if pair.issubset(names)]
        require(sid not in jets and len(pair) == 2)
        jets[sid], linked[key] = jet, sid
        rebound.append({**definition, "surface": sid})
        value, error = jet.surface()
        surfaces[sid] = {**surfaces[sid], "geometry": {"kind": "solved", "value": value}}
        errors.append(error)
    require(jets.keys() == unknown.keys() and linked.keys() == unbound.keys())
    # Keep each standard surface ID and all procedural stations. Only its
    # second, unreferenced surface slot is merged back into the owner.
    geo = {**source, "surfaces": [v for k, v in surfaces.items() if k not in linked],
           "procedural_surfaces": rebound}
    counts["surfaces"] -= len(linked)
    topo = NativeTopology({**model, "geometry": geo}, counts)
    procedures = {p["curve"]: p["definition"] for p in geo["procedural_curves"]}
    require(len(procedures) == len(geo["procedural_curves"]))
    missing = {k for k, c in curves.items() if c["geometry"]["value"]["kind"] == "unknown"}
    require(0 < len(missing) <= 128 and len(native["consolidated_pcurves"]) <= 1024)
    required = missing | boundary
    require(Counter(c for c in by_edge.values() if c in required) == Counter(required))
    consumed = set()
    for edge in topo.edges.values():
        key = edge["carrier"]["curve"]
        if key not in required:
            continue
        definition = procedures[key]
        ctx = definition["context"]
        require(definition["kind"] == "intersection" and ctx["parameter_range"] == edge["carrier"]["param_range"])
        require(Counter(s["surface"] for s in ctx["sides"]) ==
                Counter(f["surface"] for f, _ in topo.sides[edge["id"]]))
        if key not in missing:
            require(topo.curve(edge)["kind"] == "nurbs")
            continue
        value, error = _resolve_curve(topo, edge, jets, native["consolidated_pcurves"], consumed)
        curves[key] = {**curves[key], "geometry": {"kind": "solved", "value": value}}
        errors.append(error)
    geo["curves"] = list(curves.values())
    require(Counter(k for item in native["unknowns"] for k in item["links"] if k in linked) ==
            Counter(linked.keys()))
    records = [{**item, "links": [key for key in item["links"] if key not in linked]}
               for item in native["unknowns"]]
    result = {"method": "native_rolling_ball_jet", "resolved_surfaces": len(jets),
              "rebound_procedural_surfaces": len(linked), "resolved_curves": len(missing),
              "resolved_carriers": len(missing) + len(jets), "verified_boundary_curves": len(boundary),
              "fit_max_error_mm": max(errors), "approximate": True, "geometry_equivalence_verified": False}
    return geo, records, result


def recover_rolling_balls(model: dict, report: dict) -> dict | None:
    """Stage a complete candidate only after every affected boundary has evidence."""
    try:
        with np.errstate(over="raise", invalid="raise", divide="raise"):
            geometry, records, result = _repair(model, report)
    except (AttributeError, KeyError, IndexError, TypeError, ValueError, ArithmeticError, struct.error,
            np.linalg.LinAlgError):
        return None
    model["geometry"] = geometry
    model["native"]["catia"]["unknowns"] = records
    return result
