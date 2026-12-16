"""Restore explicitly bounded, constant-radius fillets on native offset shells."""

from __future__ import annotations

from collections import Counter, defaultdict
import math

import numpy as np

from . import catia_rolling_ball as rb
from .catia_topology import frame, require, xyz


def _clip_inactive_tip(jet, intervals):
    """Keep complete Hermite spans. Never sample an untrimmed zero-angle end."""
    lo = int(jet.poles[0, 0, 9] == 0)
    stop = len(jet.poles) - int(jet.poles[-1, -1, 9] == 0)
    require(0 <= lo < stop and len(intervals) == 2)
    require(all(jet.knots[lo] <= first < last <= jet.knots[stop] for first, last in intervals))
    jet.knots = jet.knots[lo:stop + 1]
    jet.poles = jet.poles[lo:stop]
    require(np.all((jet.poles[..., 9] > 1e-3) & (jet.poles[..., 9] < math.pi - 0.01)))


def _transverse(jet, limits, edge, target, other):
    # A circular station joins the ends of the two independent contact
    # curves. Both parameters must identify the same stored knot.
    indices = []
    for vertex in edge["ends"].values():
        contact, = [k for k in limits if vertex in k["ends"].values()]
        start = vertex == contact["ends"]["start"]
        t = contact["carrier"]["param_range"][0 if start else 1]
        index, = np.flatnonzero(abs(jet.knots - t) < 2e-6)
        indices.append(index)
    require(indices[0] == indices[1])
    knot = jet.knots[indices[0]]
    site = rb._evaluate(jet.knots, jet.poles, np.array([knot]))[0]
    ends, center, angle = site[:6].reshape(2, 3), site[6:9], float(site[9])
    reverse, = [r for r in [False, True] if rb._distance(ends[::-1] if r else ends, target) < rb._EDGE_MM]
    if reverse:
        ends = ends[::-1]
    a, b = (ends - center) / jet.radius
    direction = np.cross(a, b)
    direction /= np.linalg.norm(direction)
    require(0.01 < angle < math.pi - 0.01 and abs(a @ b - math.cos(angle)) < 1e-9)
    require(max(abs(np.linalg.norm(ends - center, axis=1) - jet.radius)) < 1e-9)
    # Verify the whole circular section against the independent support.
    if other["kind"] == "cylinder":
        delta = center - xyz(other["origin"])
        axis = frame(other)[:, 2]
        require(abs(jet.radius - other["radius"]) < 1e-8 and np.linalg.norm(np.cross(delta, axis)) < 1e-6)
        require(np.linalg.norm(np.cross(direction, axis)) < 1e-6)
    else:
        require(other["kind"] == "torus" and abs(jet.radius - other["minor_radius"]) < 1e-8)
        radial = center - xyz(other["center"])
        axis = frame(other)[:, 2]
        require(abs(radial @ axis) < 1e-6 and abs(np.linalg.norm(radial) - other["major_radius"]) < 1e-6)
        require(abs(direction @ axis) < 1e-6 and abs(direction @ radial) < 1e-6)
    return {"kind": "circle", "center": rb._coord(center), "radius": jet.radius,
            "axis": rb._coord(direction), "ref_direction": rb._coord(a)}, angle, rb._distance(ends, target)


def _offset_intersection(cylinder, torus, records, tori, surfaces, target):
    """UV scales on an offset pair refer to the two original radii."""
    axis = frame(torus)
    require(np.linalg.norm(np.cross(axis[:, 2], frame(cylinder)[:, 2])) < 1e-9)
    major, minor = torus["major_radius"], torus["minor_radius"]
    radius = cylinder["radius"]
    require(major > minor > 0 and radius > 0)
    original, = [t for t in tori if t["major_radius"] == major and minor < t["minor_radius"] < major
                 and np.array_equal(t["center"], xyz(torus["center"]))
                 and np.array_equal(t["axis"], xyz(torus["axis"]))
                 and np.array_equal(t["direction_x"], xyz(torus["ref_direction"]))]
    # Only accept the common radial offset when an original cylinder is
    # independently present. Recovering a scale by fitting endpoints is unsafe.
    reference, = {s["radius"] for s in surfaces if s.get("kind") == "cylinder"
                  and s["origin"] == cylinder["origin"] and s["axis"] == cylinder["axis"]
                  and s["ref_direction"] == cylinder["ref_direction"]
                  and abs((s["radius"] - radius) - (original["minor_radius"] - minor)) < 1e-6}
    candidates = []
    for p in records:
        if p["degree"] != 5 or p["extrapolation_sites"] or p["family"] not in ("a", "b"):
            continue
        uv = np.asarray([p["points"][0], p["points"][-1]])
        ends = rb._cylinder(uv * [radius / reference, 1.], cylinder)
        for reverse in (False, True):
            if rb._distance(ends[::-1] if reverse else ends, target) < rb._EDGE_MM:
                candidates.append((p, reverse))
    require(len(candidates) == 1)
    record, reverse = candidates[0]
    mate, = [p for p in records if p["id"] != record["id"] and p["knots"] == record["knots"]
             and p["range"] == record["range"] and p["degree"] == 5 and p["extrapolation_sites"] == 0
             and p["family"] in ("a", "b")]
    require(len({p["id"] for p in records}) == len(records))
    knots = np.asarray(record["knots"])
    require(2 <= len(knots) <= 128 and record["range"] == [0., knots[-1]] and knots[0] == 0
            and np.isfinite(knots).all() and np.all(np.diff(knots) > 0))

    def controls(p):
        blocks = [np.asarray(p[k], dtype=float) for k in ("points", "first_derivatives", "second_derivatives")]
        require(all(b.shape == (len(knots), 2) and np.isfinite(b).all() for b in blocks))
        return rb._spans(knots, *blocks)

    first, second = controls(record), controls(mate)
    deviations = []

    def evaluate(t):
        u = (1 - t if reverse else t) * knots[-1]
        p = rb._cylinder(rb._evaluate(knots, first, u) * [radius / reference, 1.], cylinder)
        theta, phi = (rb._evaluate(knots, second, u) / [major, original["minor_radius"]]).T
        ring = major + minor * np.cos(phi)
        q = xyz(torus["center"]) + np.stack([ring * np.cos(theta), ring * np.sin(theta),
                                              minor * np.sin(phi)], axis=-1) @ axis.T
        gap = rb._distance(p, q)
        require(gap < rb._EDGE_MM)
        deviations.append(gap)
        return p

    require(rb._distance(evaluate(np.array([0., 1.])), target) < rb._EDGE_MM)
    cuts = knots / knots[-1]
    curve, error = rb._fit_curve(1 - cuts[::-1] if reverse else cuts, evaluate)
    return curve, error, max(deviations), [record["id"], mate["id"]]


def bind_ball_trims(model: dict) -> dict:
    """Mutate only a private CADIR candidate. Caller verifies every other carrier and shell."""
    geo, native = model["geometry"], model["native"]["catia"]
    surfaces, curves = ({item["id"]: item for item in geo[k]} for k in ("surfaces", "curves"))
    faces = {f["id"]: f for f in geo["faces"]}
    owners = {loop["id"]: loop["face"] for loop in geo["loops"]}
    edges = {e["id"]: e for e in geo["edges"]}
    vertices = {v["id"]: v["point"] for v in geo["vertices"]}
    points = {p["id"]: xyz(p["position"]) for p in geo["points"]}
    by_face, by_edge = defaultdict(list), defaultdict(list)
    for use in geo["coedges"]:
        owner = owners[use["owner_loop"]]
        by_face[owner].append(edges[use["edge"]])
        by_edge[use["edge"]].append(owner)
    definitions = [p for p in geo["procedural_surfaces"] if p["definition"]["kind"] == "rolling_ball_jet"]
    packets = native["consolidated_rolling_ball_continuations"]
    records = native["consolidated_pcurves"]
    require(0 < len(definitions) == len(packets) <= 32 and len(records) <= 1024)
    rebound, jets, contact, errors, gaps, used = {}, {}, {}, [], [], set()
    for definition in definitions:
        stations = definition["definition"]["stations"]
        ends = [stations[0]["knot"], stations[-1]["knot"]]
        packet, = [p for p in packets if np.array_equal(np.asarray(p["current_u_bits"], dtype="<u8").view("<f8"), ends)]
        jet = rb._Jet(definition["definition"], packet, allow_collapsed_tip=True)
        pair = jet.limits(curves)
        face, = [f for f, items in by_face.items() if pair <= {e["carrier"]["curve"] for e in items}]
        limits = [e for e in by_face[face] if e["carrier"]["curve"] in pair]
        require(len(limits) == len(pair) == 2 and face not in jets)
        _clip_inactive_tip(jet, [e["carrier"]["param_range"] for e in limits])
        current, sid = definition["surface"], faces[face]["surface"]
        require(current not in rebound and surfaces[current]["geometry"]["value"]["construction"] == definition["id"])
        require(surfaces[sid]["geometry"]["value"]["kind"] == "unknown")
        require(faces[face]["loops"]["kind"] == "classified" and not faces[face]["loops"]["inner"])
        rebound[current], jets[face], contact[face] = sid, jet, limits
        value, error = jet.surface()
        surfaces[sid]["geometry"] = {"kind": "solved", "value": value}
        errors.append(error)
        definition["surface"] = sid
    require(len({j.offset for j in jets.values()}) == len(packets))
    procedures = {p["curve"]: p["definition"] for p in geo["procedural_curves"]}
    mapped, transverse, paired = [], [], {}
    surface_values = [s["geometry"]["value"] for s in surfaces.values()]
    for edge in edges.values():
        key = edge["carrier"]["curve"]
        if curves[key]["geometry"]["value"]["kind"] != "unknown":
            continue
        siblings = by_edge[edge["id"]]
        sids = [faces[f]["surface"] for f in siblings]
        values = [surfaces[k]["geometry"]["value"] for k in sids]
        if not (set(siblings) & jets.keys() or {s.get("kind") for s in values} == {"cylinder", "torus"}):
            continue
        if any(v.get("kind") == "plane" for v in values):
            continue  # A face-plane split requires separate CGM parameter evidence.
        proc = procedures[key]
        ctx = proc["context"]
        require(proc["kind"] == "intersection" and ctx["parameter_range"] == edge["carrier"]["param_range"] == [0., 1.])
        require(Counter(sids) == Counter(s["surface"] for s in ctx["sides"]))
        target = np.array([points[vertices[edge["ends"][k]]] for k in ("start", "end")])
        if set(siblings) & jets.keys():
            face, = set(siblings) & jets.keys()
            other, = [v for v in values if v["kind"] != "nurbs"]
            value, angle, gap = _transverse(jets[face], contact[face], edge, target, other)
            edge["carrier"]["param_range"] = ctx["parameter_range"] = [0., angle]
            transverse.append(edge["id"])
        else:
            a, b = sorted(values, key=lambda s: s["kind"])
            value, error, gap, witnesses = _offset_intersection(
                a, b, records, native["consolidated_tori"], surface_values, target)
            require(not used.intersection(witnesses))
            used.update(witnesses)
            paired[edge["id"]] = witnesses
            errors.append(error)
        gaps.append(gap)
        curves[key]["geometry"] = {"kind": "solved", "value": value}
        mapped.append(edge["id"])
    require(transverse and used)
    unknowns = native["unknowns"]
    require(Counter(k for item in unknowns for k in item["links"] if k in rebound) == Counter(rebound.keys()))
    for item in unknowns:
        item["links"] = [k for k in item["links"] if k not in rebound]
    geo["surfaces"] = [s for k, s in surfaces.items() if k not in rebound]
    return {"mapped_faces": sorted(jets), "mapped_edges": mapped, "transverse_arcs": transverse,
            "paired_native_trims": sorted(used), "paired_by_edge": paired, "fit_max_error_mm": max(errors),
            "max_support_or_endpoint_gap_mm": max(gaps), "rebound_procedural_surfaces": len(rebound)}
