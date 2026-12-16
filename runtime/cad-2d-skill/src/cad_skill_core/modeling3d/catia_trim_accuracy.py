"""Local fit evidence for native intersections of two perpendicular cylinders.

A domain-map fit tolerance is meaningful here only if its exact parameter
interval belongs to an independently identified cylindrical trim. No global
file tolerance or nearest-curve assignment is inferred.
"""

from __future__ import annotations

from collections import Counter, defaultdict
import math
import struct

import numpy as np

from .catia_topology import NativeTopology, frame, require, xyz


def _fit_limit(record: dict, raw: bytes, start: int) -> float:
    data = record["data"]
    accuracy = data["accuracy"]
    low, high = data["target_range"]
    limit = accuracy["fit_tolerance"]
    require(data["kind"] == "domain25" and record["class"] == 0x25 and data["selector"] == 5509)
    require(data["sites"] == {"kind": "upper", "parameter": high} and data["source"]["kind"] == "sampled")
    require(math.isfinite(high) and low == 0 < high)
    require(accuracy["closure"] == "fitted" and 0 < limit <= 0.001 and limit == accuracy["signed"])
    # The encoded domain packet repeats both the upper site and its
    # accuracy at the end. Check the primary fields and the repeated pair.
    payload = bytes.fromhex(record["payload"])
    expected = struct.pack("<3d", low, high, limit)
    prefix = b"\xb2\x03\x25" + bytes([len(payload), record["header_token"]])
    require(raw.startswith(prefix + payload, record["byte_offset"] - start))
    require(payload.startswith(b"\x82\x08") and payload[4] == 8 and payload[7:10] == b"\x0a\x85\x15")
    require(payload[10:34] == expected and payload.endswith(expected[8:]) and len(payload) >= 50)
    return limit


def _trim_points(record: dict, raw: bytes, start: int) -> np.ndarray:
    require(record["family"] == "b" and record["degree"] == 5 and record["extrapolation_sites"] == 0)
    knots = record["knots"]
    require(3 <= len(knots) <= 4 and all(x < y for x, y in zip(knots, knots[1:])))
    require([knots[0], knots[-1]] == record["range"])
    # Native family B stores U and V in separate arrays for each derivative.
    blocks = [np.asarray(record[key], dtype="<f8") for key in ("points", "first_derivatives", "second_derivatives")]
    require(all(a.shape == (len(knots), 2) and np.isfinite(a).all() for a in blocks))
    token = 4 * len(knots) + 1
    body = (bytes([0x15, token, 0x0C]) + np.asarray(knots, dtype="<f8").tobytes() + bytes([token, 1])
            + blocks[0].T.tobytes() + blocks[1].T.tobytes() + b"\x05" + blocks[2].T.tobytes()
            + struct.pack("<2d", *record["range"]) + b"\x07\x00")
    offset = record["byte_offset"] - start
    require(raw.startswith(b"\xb2\x03\x20", offset))
    end = offset + 5 + raw[offset + 3]
    require(end - len(body) - offset in (6, 7) and raw.startswith(body, end - len(body)))
    return blocks[0]


def _trims(native: dict) -> list:
    # Full double-precision interval equality is required on both sides.
    domains = [r for r in native["consolidated_domain_relations"] if r["data"].get("selector") == 5509]
    require(0 < len(domains) <= 512)
    intervals = Counter(tuple(r["data"]["target_range"]) for r in native["consolidated_domain_relations"]
                        if "target_range" in r["data"])
    curves = defaultdict(list)
    for item in native["consolidated_pcurves"]:
        curves[tuple(item["range"])].append(item)
    records = []
    for domain in domains:
        interval = tuple(domain["data"]["target_range"])
        require(intervals[interval] == 1)
        curve, = curves[interval]
        records.append((domain, curve))
    offsets = {r["byte_offset"] for pair in records for r in pair}
    require(len(offsets) == 2 * len(domains))
    lower, upper = min(offsets), max(offsets)
    segment, = (s for s in native["finjpl_segments"] if s["byte_offset"] <= lower
                and upper < s["byte_offset"] + s["byte_len"])
    start = segment["byte_offset"]
    require(len(segment["data"]) == 2 * segment["byte_len"] <= 32 * 1024 * 1024)
    raw = bytes.fromhex(segment["data"])
    require(raw.startswith(b"FINJPL  \x01\x01\x00\x01"))
    return [(_trim_points(c, raw, start), _fit_limit(d, raw, start)) for d, c in records]


def _lift(uv: np.ndarray, surface: dict) -> np.ndarray:
    radius = surface["radius"]
    require(radius > 0 and math.isfinite(radius))
    # The consolidated chart's first coordinate is arc length, not radians.
    theta, z = uv[..., 0] / radius, uv[..., 1]
    local = np.stack((radius * np.cos(theta), radius * np.sin(theta), z), axis=-1)
    return local @ frame(surface).T + xyz(surface["origin"])


def _limits(model: dict, topo: NativeTopology) -> dict[str, float]:
    trims = _trims(model["native"]["catia"])
    endpoints = np.array([p[[0, -1]] for p, _ in trims])
    groups = defaultdict(list)
    for key, edge in topo.edges.items():
        if topo.curve(edge)["kind"] != "unknown":
            continue
        sides = [topo.surface(face) for face, _ in topo.sides[key]]
        if any(s["kind"] != "cylinder" for s in sides):
            continue
        require(abs(frame(sides[0])[:, 2] @ frame(sides[1])[:, 2]) < 1e-10)
        bounds = topo.endpoints(edge)
        matches = []
        for i, surface in enumerate(sides):
            ends = _lift(endpoints, surface)
            # Identify the trim by both native vertices using the regular
            # precision bound, before consulting the fit limit.
            direct = np.linalg.norm(ends - bounds, axis=2).max(axis=1)
            reverse = np.linalg.norm(ends[:, ::-1] - bounds, axis=2).max(axis=1)
            indices = np.flatnonzero(np.minimum(direct, reverse) < 1e-5)
            if not len(indices):
                continue
            require(not matches)
            other = sides[1 - i]
            axis = frame(other)[:, 2]
            for j in indices:
                uv, tol = trims[j]
                delta = _lift(uv, surface) - xyz(other["origin"])
                distances = np.linalg.norm(np.cross(delta, axis), axis=1)
                require(np.max(abs(distances - other["radius"])) <= tol)
                matches.append(int(j))
        require(bool(matches))
        groups[tuple(matches)].append(key)

    # Translated holes can have indistinguishable local charts. Accept only
    # disjoint complete groups with the same number of records and edges.
    # Taking their minimum is conservative under every possible bijection.
    require(Counter(j for group in groups for j in group) == Counter(range(len(trims))))
    result = {}
    for group, keys in groups.items():
        require(len(keys) == len(group))
        limit = min(trims[j][1] for j in group)
        result.update(dict.fromkeys(keys, limit))
    return result


def native_trim_limits(model: dict, topo: NativeTopology) -> dict[str, float]:
    """Return local evidence only. The caller applies its independent absolute cap."""
    try:
        with np.errstate(over="raise", invalid="raise", divide="raise"):
            return _limits(model, topo)
    except (AttributeError, KeyError, IndexError, TypeError, ValueError, ArithmeticError, struct.error):
        return {}
