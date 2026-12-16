"""Recover native clamped, ruled spline patches from the CATPart A5 frame table.

The reader exposes some B-rep owners as unknown despite decoding the underlying
polynomial patches separately. A solution must be unique for every affected
face, and both incident patches must supply the very same missing boundary.
"""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from hashlib import sha256
from math import comb
from pathlib import Path
import re
import struct

import numpy as np

from .catia_intersections import recover_intersections
from .catia_topology import NativeTopology, frame as orientation, require, xyz


# Native topological vertices are binary32. Matching never snaps a vertex or
# increases the file's declared tolerance. The two spline witnesses are doubles.
_VERTEX_MM = 1e-5
_POLE_MM = 1e-9
# Absolute cap on an original curve extension. Only applies after the
# original carrier's polynomial has been independently reconstructed.
_EXTENSION_CAP_MM = 0.003
_ERRORS = (ArithmeticError, AttributeError, IndexError, KeyError, StopIteration, TypeError, ValueError, struct.error)


def _patch(row):
    """Return both end rulings and all poles of a clamped (5, 1) patch."""
    source = row["source_object"]
    require(source["format"] == "catia" and source["instance_path"] == []
            and re.fullmatch(r"cgm-a5-surface-frame:\d{10}", source["object_id"])
            and re.fullmatch(r"catia:freeform:surf#\d+", row["id"]))
    value = row["geometry"]["value"]
    require(value["kind"] == "nurbs" and value["normal_reversed"] is False
            and value["u_periodic"] is False and value["v_periodic"] is False
            and value["poles"]["kind"] == "polynomial"
            and value["u_degree"] == 5 and value["v_degree"] == 1)
    net = value["poles"]["rows"]
    require(6 <= len(net) <= 64 and all(len(pair) == 2 for pair in net))
    for axis, size, degree in (("u", len(net), 5), ("v", 2, 1)):
        knots = value[axis + "_knots"]
        require(len(knots) == size + degree + 1 and np.isfinite(knots).all()
                and knots == sorted(knots) and knots[0] < knots[-1]
                and knots.count(knots[0]) == knots.count(knots[-1]) == degree + 1)
    poles = np.array([[xyz(p) for p in pair] for pair in net])
    require(np.min(np.linalg.norm(poles[:, 1] - poles[:, 0], axis=1)) > _VERTEX_MM)
    return poles


def _frames(topo):
    live = {f["surface"] for f in topo.faces.values()}
    require(len(live) == len(topo.faces))
    auxiliary = [row for key, row in topo.surfaces.items() if key not in live]
    require(0 < len(auxiliary) <= 1024 and len(topo.faces) <= 1024)
    frames = {row["source_object"]["object_id"]: (_patch(row), row["geometry"]["value"]) for row in auxiliary}
    require(len(frames) == len(auxiliary))
    return frames


def _split_frame(model, frames):
    """Recover a complete A5 pole array at the wrap of a FINJPL segment.

    The curve data, degrees and both knot intervals precede the segment
    wrap. Require the fixed footer before the first decoded chart and two
    independently decoded neighbours sharing the candidate's boundaries.
    """
    by_offset = {int(k.split(":")[-1]): frame for k, frame in frames.items()}
    start, stop = min(by_offset), max(by_offset)
    offset = stop + 482
    segments = [s for s in model["native"]["catia"]["finjpl_segments"]
                if s["byte_offset"] <= start - 95 and offset + 391 <= s["byte_offset"] + s["byte_len"]]
    if len(segments) != 1:
        return None
    segment, = segments
    require(len(segment["data"]) == 2 * segment["byte_len"] <= 32 * 1024**2)
    raw = bytes.fromhex(segment["data"])
    base = segment["byte_offset"]
    before, after = stop - base, start - base
    at = offset - base
    header = b"\xa5\x03\x34\xd4\x01\x00\x00\x19\x15\x09\x0c"
    if not raw.startswith(header, at):
        return None
    require(raw.startswith(b"FINJPL  \x01\x01\x00\x01") and raw.startswith(header, before)
            and raw.startswith(header, after) and raw.startswith(b"\xb2\x03", at + 387))
    footer = raw[after-95:after]
    require(len(footer) == 95 and footer == raw[before+387:at] == raw[after+387:after+482]
            and footer.endswith(b"\xb2\x03\x2e\x01\x05\x05"))

    def extract(pos):
        require(raw[pos+27:pos+30] == b"\x05\x09\x0c" and raw[pos+46] == 1
                and raw[pos+335:pos+339] == b"\x05" * 4)
        u, v = struct.unpack_from("<2d", raw, pos+11), struct.unpack_from("<2d", raw, pos+30)
        require(0 == u[0] < u[1] and v[0] < v[1]
                and struct.unpack_from("<6d", raw, pos+339) == (*u, 0., v[1]-v[0], 1., 0.))
        poles = np.frombuffer(raw, dtype="<f8", count=36, offset=pos+47).reshape(6, 2, 3)
        require(np.isfinite(poles).all())
        return poles, {
            "kind": "nurbs", "u_degree": 5, "v_degree": 1, "normal_reversed": False,
            "u_periodic": False, "v_periodic": False, "u_knots": np.repeat(u, 6).tolist(),
            "v_knots": np.repeat(v, 2).tolist(),
            "poles": {"kind": "polynomial", "rows": [[dict(zip("xyz", p.tolist())) for p in pair]
                                                      for pair in poles]},
        }

    require(extract(before)[1] == by_offset[stop][1] and extract(after)[1] == by_offset[start][1])
    poles, value = extract(at)
    require(np.linalg.norm(poles[0, 0] - by_offset[stop][0][-1, 1]) < _POLE_MM
            and np.max(np.linalg.norm(poles[:, 1] - by_offset[start][0][:, 0], axis=1)) < _POLE_MM
            and np.min(np.linalg.norm(poles[:, 1] - poles[:, 0], axis=1)) > _VERTEX_MM)
    name = f"cgm-a5-surface-frame:{offset:010d}"
    frames[name] = poles, value
    return name


def _bezier_tail(poles, ends):
    """Trim a clamped Bezier at one end, using a strictly monotone coordinate."""
    if (len(poles) != 6 or np.linalg.norm(poles[-1] - ends[1]) >= _VERTEX_MM
            or np.linalg.norm(poles[0] - ends[0]) < _VERTEX_MM):
        return None
    delta = np.diff(poles, axis=0)
    axes = np.flatnonzero((delta.min(axis=0) > 0) | (delta.max(axis=0) < 0))
    if not len(axes):
        return None
    k = axes[np.argmax(np.abs(poles[-1, axes] - poles[0, axes]))]
    low, high = 0., 1.
    for _ in range(48):
        middle = (low + high) / 2
        _, right = _split(poles, middle)
        if (right[0, k] < ends[0, k]) == (poles[0, k] < poles[-1, k]):
            low = middle
        else:
            high = middle
    if 0 < low < high < 1 and np.linalg.norm(right[0] - ends[0]) < _VERTEX_MM:
        return right
    return None


def _trimmed_match(frames, edges):
    # End cuts can introduce vertices on a curved side. Identify the chart
    # by *all* the unknown shared edges, independently of the known cutter.
    require(2 <= len(edges) <= 4)
    for name, frame in frames.items():
        poles, _ = frame
        if not any(np.min(np.linalg.norm(poles[[0, -1]] - p, axis=2)) < _VERTEX_MM
                   for pair in edges for p in pair):
            continue
        try:
            for pair in edges:
                _boundary(frame, pair, trim=True)
        except ValueError:
            continue
        yield name


def _match(topo, frames, unknown, *, trimmed=False):
    # All boundary vertices must lie on the two end rulings. This includes
    # a part-way trim by a plane. Never choose the nearest of several fits.
    ends = np.stack([net[[0, -1]] for net, _ in frames.values()])
    base = ends[:, :, 0, None]
    tangent = ends[:, :, 1, None] - base
    squared = np.sum(tangent**2, axis=-1)
    names = list(frames)
    result = {}
    for face in topo.faces.values():
        if face["surface"] not in unknown:
            continue
        loops = face["loops"]
        require(loops["kind"] == "classified" and not loops["inner"])
        boundary = list(topo.ring(loops["outer"]))
        require(3 <= len(boundary) <= (6 if trimmed else 4))
        points = np.array([topo.endpoints(edge)[0 if use["sense"] == "forward" else 1]
                           for use, edge in boundary])
        t = np.clip(np.sum((points - base) * tangent, axis=-1) / squared, 0, 1)
        distance = np.linalg.norm(base + t[..., None] * tangent - points, axis=-1)
        candidates = np.flatnonzero(distance.min(axis=1).max(axis=1) < _VERTEX_MM)
        if not len(candidates) and trimmed:
            edges = [topo.endpoints(e) for _, e in boundary if topo.curve(e)["kind"] == "unknown"]
            name, = _trimmed_match(frames, edges)
            result[face["surface"]] = name
            continue
        index, = candidates
        require(np.all((distance[index] < _VERTEX_MM).sum(axis=0) == 1)
                and np.all(distance[index].min(axis=1) < _VERTEX_MM))
        result[face["surface"]] = names[index]
    require(result.keys() == unknown and len(set(result.values())) == len(result))
    return result


def _boundary(frame, ends, *, trim=False):
    """Restrict an exact polynomial patch to a side. Return poles in edge order."""
    poles, value = frame
    found = []
    for a, b in poles[[0, -1]]:
        direction = b - a
        t = np.clip((ends - a) @ direction / (direction @ direction), 0, 1)
        section = a + t[:, None] * direction
        if np.max(np.linalg.norm(section - ends, axis=1)) < _VERTEX_MM:
            require(abs(t[0] - t[1]) > 1e-8)
            found.append((section, np.array([0., 0., 1., 1.]), 1))
    knots = np.array(value["u_knots"])
    knots = (knots - knots[0]) / (knots[-1] - knots[0])
    for row in (poles[:, 0], poles[:, 1]):
        for section, seq in ((row, knots), (row[::-1], 1 - knots[::-1])):
            if np.max(np.linalg.norm(section[[0, -1]] - ends, axis=1)) < _VERTEX_MM:
                found.append((section, seq, 5))
            elif trim:
                for direction in (1, -1):
                    part = _bezier_tail(section, ends[::direction])
                    if part is not None:
                        found.append((part[::direction], seq, 5))
    only, = found
    return only


def _common_edge(first, second, ends, *, native_limit=None):
    left, knots, degree = _boundary(first, ends, trim=native_limit is not None)
    right, other, degree2 = _boundary(second, ends, trim=native_limit is not None)
    require(left.shape == right.shape and degree == degree2 and np.array_equal(knots, other))
    error = float(np.linalg.norm(left - right, axis=1).max())
    # Equal basis functions form a partition of unity. The largest pole
    # discrepancy therefore bounds the gap along the entire shared trace.
    require(error < (_POLE_MM if native_limit is None else native_limit))
    return {
        "kind": "nurbs", "degree": degree, "knots": knots.tolist(), "periodic": False,
        "poles": {"kind": "polynomial", "points": [dict(zip("xyz", p.tolist())) for p in left]},
    }, error


def _split(points, t):
    """Bezier subdivision preserves both parameter intervals exactly."""
    left, right = [points[0]], [points[-1]]
    while len(points) > 1:
        points = (1 - t) * points[:-1] + t * points[1:]
        left.append(points[0])
        right.append(points[-1])
    return np.array(left), np.array(right[::-1])


def _bernstein_product(a, b):
    def factors(n):
        return np.array([comb(n, j) for j in range(n + 1)], float)

    n, m = len(a) - 1, len(b) - 1
    return np.convolve(a * factors(n), b * factors(m)) / factors(n + m)


def _composed_gap(grid, uv, poles):
    """Bound an entire UV trim against a retained quintic in a common degree-30 basis."""
    u, v = uv.T
    require(uv.shape == (6, 2) and np.all((0 <= uv) & (uv <= 1)))

    def power(f, n):
        result = np.ones(1)
        for _ in range(n):
            result = _bernstein_product(result, f)
        return result

    composed = np.zeros((31, 3))
    for i in range(6):
        basis = comb(5, i) * _bernstein_product(power(u, i), power(1 - u, 5 - i))
        composed += _bernstein_product(basis, 1 - v)[:, None] * grid[i, 0]
        composed += _bernstein_product(basis, v)[:, None] * grid[i, 1]
    elevated = np.stack([_bernstein_product(p, np.ones(26)) for p in poles.T], axis=1)
    return float(np.max(np.linalg.norm(composed - elevated, axis=1)))


def _pcurve_poles(native, patch, interval):
    """Decode an unsegmented family B trim with both endpoint derivatives."""
    pair = [p for p in native["consolidated_pcurves"] if p["range"] == interval]
    require(len(pair) == 2 and pair[0]["support_id"] != pair[1]["support_id"])
    window = np.array([[patch[key + "_knots"][i] for key in "uv"] for i in (0, -1)])
    size = window[1] - window[0]
    curve, = [p for p in pair if np.all((window[0] <= p["points"]) & (p["points"] <= window[1]))]
    require(curve["degree"] == 5 and curve["family"] == "b" and curve["extrapolation_sites"] == 0
            and curve["knots"] == interval and curve["tail"] == "0700")
    pos = curve["byte_offset"]
    segment, = (s for s in native["finjpl_segments"]
                if s["byte_offset"] <= pos and pos + 144 <= s["byte_offset"] + s["byte_len"])
    offset = 2 * (pos - segment["byte_offset"])
    p, d, dd = (np.asarray(curve[k], dtype="<f8") for k in ("points", "first_derivatives", "second_derivatives"))
    require(p.shape == d.shape == dd.shape == (2, 2))
    bounds = struct.pack("<2d", *interval)
    packet = (b"\xb2\x03\x20\x8b\x05\x08" + struct.pack("<H", curve["support_id"]) + b"\x15\x09\x0c"
              + bounds + b"\x09\x01" + p.T.tobytes() + d.T.tobytes() + b"\x05" + dd.T.tobytes()
              + bounds + b"\x07\x00")
    require(packet == bytes.fromhex(segment["data"][offset:offset + 288]))
    dt = interval[1] - interval[0]
    controls = np.empty((6, 2))
    controls[[0, 5]] = p
    controls[[1, 4]] = p + dt * d * np.array([[1.], [-1.]]) / 5
    controls[[2, 3]] = 2 * controls[[1, 4]] - p + dt**2 * dd / 20
    return (controls - window[0]) / size


def _retained_trim(native, frame, cutter, value, interval, poles, limit):
    """Prove an existing extended cutter trace independently of rounded vertices.

    The existing 3D curve, its trims and the topology remain untouched. A
    vertex alone cannot authorize an extension or adjust any missing edge.
    """
    grid, patch = frame
    lo, hi = interval
    require(grid.shape == (6, 2, 3) and poles.shape == (6, 3) and lo < hi
            and value["degree"] == 5 and value["periodic"] is False and value["knots"] == [lo] * 6 + [hi] * 6)
    if cutter == "cylinder":
        knots = patch["u_knots"]
        require(knots[0] <= lo < hi <= knots[-1])
        a, b = (np.asarray(interval) - knots[0]) / (knots[-1] - knots[0])
        candidates = [_split(_split(row, b)[0], a / b)[1] for row in (grid[:, 0], grid[:, 1])]
        gap, = [g for section in candidates if (g := np.linalg.norm(section - poles, axis=1).max()) < _POLE_MM]
        return float(gap)
    require(cutter == "cone")
    gap = _composed_gap(grid, _pcurve_poles(native, patch, interval), poles)
    require(gap < limit)
    return gap


def _original_vertices(native, points):
    # The source stream stores these contour vertices separately from the
    # polynomial carriers. Check their binary32 packets without changing them.
    require(len(points) <= 64)
    witnesses = Counter()
    for p in points.values():
        require(np.array_equal(np.asarray(p, dtype="<f4"), p))
        witnesses[b"\x05\x08\x01" + struct.pack("<3f", *p)] += 1
    require(len(points) == len(witnesses))
    for segment in native["finjpl_segments"]:
        require(len(segment["data"]) == 2 * segment["byte_len"] <= 32 * 1024**2)
        raw = bytes.fromhex(segment["data"])
        for packet in witnesses:
            witnesses[packet] -= raw.count(packet)
    require(not any(witnesses.values()))


def _domain_fit(native, record):
    """Check a local fitted parameter map and both accuracy fields in the native bytes."""
    data = record["data"]
    packet = record.get("frame", record)
    accuracy, src = data["accuracy"], data["source"]
    fit = accuracy["fit_tolerance"]
    lo, hi = data["target_range"]
    a, b = src["range"]
    selector = data["selector"]
    sites = {5508: {"kind": "both", "lower": lo, "upper": hi},
             5510: {"kind": "lower", "parameter": lo}, 5511: {"kind": "absent"}}
    require(data["sites"] == sites[selector] and src["kind"] == "sampled" and lo < hi and a < b
            and accuracy["closure"] == "fitted" and 0 < fit == accuracy["signed"] <= 5e-4)
    payload = bytes.fromhex(packet["payload"])
    require(packet["flag"] == 3 and packet["width"] == 1 and len(payload) <= 4096)
    if "frame" in record:
        header = b"\xa5\x03\x25" + struct.pack("<I", len(payload))
    else:
        require(record["class"] == 0x25 and data["kind"] == "domain25")
        header = b"\xb2\x03\x25" + bytes([len(payload)])
    encoded = header + bytes([packet["header_token"]]) + payload
    pos = packet["byte_offset"]
    segment, = (s for s in native["finjpl_segments"]
                if s["byte_offset"] <= pos and pos + len(encoded) <= s["byte_offset"] + s["byte_len"])
    i = 2 * (pos - segment["byte_offset"])
    fields = b"\x0a" + struct.pack("<H5d", selector, lo, hi, fit, a, b)
    require(encoded == bytes.fromhex(segment["data"][i:i+2*len(encoded)])
            and payload.startswith(b"\x82") and 5 <= payload.find(fields) <= 10
            and payload.endswith(struct.pack("<d", fit)))
    return fit


def _cutter_distance(surface, points):
    delta = points - xyz(surface["origin"])
    xyz_local = delta @ orientation(surface)
    radial = np.linalg.norm(xyz_local[:, :2], axis=1)
    if surface["kind"] == "cylinder":
        require(surface["radius"] > 0)
        return np.abs(radial - surface["radius"])
    require(surface["kind"] == "cone" and 0 < surface["half_angle"] < np.pi/2
            and surface["radius"] == 0 and np.all(xyz_local[:, 2] > 0))
    return np.abs(radial - np.tan(surface["half_angle"]) * xyz_local[:, 2])


def _retained_evidence(native, topo, traces):
    """Locate native trims on extended, already decoded curves without editing them.

    Two overlapping traces are admissible only when a native map identifies
    the same interval on both, the common cylinder trace is a subcurve of
    its successor, and the original vertices witness the two trim sites.
    """
    require(0 < len(traces) <= 64)
    records = native["consolidated_a_class25_maps"] + native["consolidated_domain_relations"]
    maps = [r for r in records if r["data"].get("selector") in {5508, 5510, 5511}]
    fitted, checks = {}, {}
    for key, (edge, support, cutter, poles) in traces.items():
        if cutter["kind"] != "cylinder":
            continue
        interval = edge["carrier"]["param_range"]
        direct, = (r for r in maps if r["data"]["selector"] in {5508, 5510}
                   and r["data"]["target_range"] == interval)
        data = direct["data"]
        fit = _domain_fit(native, direct)
        fitted[key] = data, fit
        if data["selector"] == 5510:
            inverse, = (r for r in maps if r["data"]["selector"] == 5511
                        and r["data"]["source"]["range"] == interval
                        and r["data"]["target_range"] == data["source"]["range"])
            require(_domain_fit(native, inverse) == fit)
            checks[key] = (poles[[0, -1]], [fit, fit])

    for key, (data, fit) in fitted.items():
        if data["selector"] != 5508:
            continue
        edge, support, cutter, poles = traces[key]
        before, = (k for k, (e, s, c, _) in traces.items()
                   if s == support and c["kind"] == "cone" and e["ends"]["end"] == edge["ends"]["start"])
        after, = (k for k, (e, s, c, _) in traces.items()
                  if s == support and c == cutter and e["ends"]["start"] == edge["ends"]["end"])
        require(before not in checks and fitted[after][0]["selector"] == 5510)
        start, end = traces[before][0]["carrier"]["param_range"]
        link, = (r for r in maps if r["data"]["selector"] == 5511
                 and r["data"]["target_range"] == data["source"]["range"]
                 and r["data"]["source"]["range"][1] == end)
        linked_fit = _domain_fit(native, link)
        cut = link["data"]["source"]["range"][0]
        a, b = traces[after][0]["carrier"]["param_range"]
        low, high = data["target_range"]
        require(start < cut < end and abs(a - low) < 1e-12 and a < high < b)
        tail = _split(traces[before][3], (cut - start) / (end - start))[1]
        head = _split(traces[after][3], (high - a) / (b - a))[0]
        require(np.max(np.linalg.norm(head - poles, axis=1)) < _POLE_MM
                and np.max(np.linalg.norm(tail - poles, axis=1)) <= fit + linked_fit
                and np.max(np.linalg.norm(tail[[0, -1]] - topo.endpoints(edge), axis=1)) < _VERTEX_MM)
        checks[before] = (np.stack([traces[before][3][0], tail[0]]), [_VERTEX_MM, _VERTEX_MM])
        checks[key] = (poles[[0, -1]], [fit + linked_fit, fit])
        checks[after][0][0] = head[-1]

    require(checks.keys() == traces.keys())
    result = []
    for key, (points, limits) in checks.items():
        edge, _, cutter, _ = traces[key]
        vertices = topo.endpoints(edge)
        gap = np.linalg.norm(points - vertices, axis=1)
        distance = np.maximum(_cutter_distance(cutter, vertices), _cutter_distance(cutter, points))
        require(np.all(gap <= limits) and np.all(distance <= limits))
        result.append({"edge": key, "trim_endpoint_gap_mm": gap.tolist(),
                       "cutter_residual_mm": distance.tolist(), "verification_limits_mm": limits})
    return result


def _listing(ids):
    require(len(ids) > 8)
    return ", ".join(sorted(ids)[:8]) + f" and {len(ids) - 8} more."


def _check_losses(model, report, topo, unknown, affected):
    """Account for each decoder and exporter blocker against this exact shell."""
    from .catia_input import _HISTORY_ONLY

    decode = report["decode_report"]
    require(decode["transfer"]["geometry_transferred"] is True
            and all(w["severity"] in {"warning", "info"} for w in report["check_report"]["findings"]))
    messages = Counter()
    for row in decode["losses"]:
        if row["severity"] in {"warning", "info"}:
            continue
        code = row["code"]["value"]
        require(row["severity"] == "blocking" and code["namespace"] == "catia")
        if code["code"] not in _HISTORY_ONLY:
            require(code["code"] == "geometry.unresolved-carriers" and code["kind"] == "geometry_not_transferred")
            messages[row["message"]] += 1
    expected = Counter([f"The transferred model retains {len(affected)} unresolved curve carriers and "
                        f"{len(unknown)} unresolved surface carriers without exact procedural constructions. "
                        f"Curve carriers: {_listing(affected)} Surface carriers: {_listing(unknown)}"])
    for sid in unknown:
        source = topo.surfaces[sid]["source_object"]["object_id"]
        require(re.fullmatch(r"cgm-carrier:[0-9a-f]{6}", source))
        token = int(source.split(":")[1], 16)
        expected[f"Left standard face carrier {token:#x} unknown because its class-0x5f record "
                 "is a compact face node or failed counted-owner validation."] += 1
    require(expected == messages and len(expected) == len(unknown) + 1)

    missing = {key for key, edge in topo.edges.items() if topo.curve(edge)["kind"] == "unknown"}
    omitted, expected = set(), Counter()
    for key, face in topo.faces.items():
        classified = face["loops"]["kind"] == "classified"
        label = "outer" if classified else "unclassified"
        if face["surface"] not in unknown:
            loops = [face["loops"]["outer"]] if classified else face["loops"]["loops"]
            bad = [loop for loop in loops if any(e["id"] in missing for _, e in topo.ring(loop))]
            if not bad:
                continue
            loop, = bad
            expected[(f"face-omitted-{label}-loop",
                      f"face {key} omitted loop {loop} because the loop has no writable topology")] += 1
            if classified:
                expected[("loop-no-continuous-ordering",
                          f"loop {loop} has no continuous vertex-to-vertex coedge ordering")] += 1
                expected[("face-no-writable-bounds", f"face {key} has no writable bounds")] += 1
            else:
                expected[("face-incomplete-bounds",
                          f"face {key} was omitted because a boundary could not be written")] += 1
        omitted.add(key)
        expected[(f"shell-omitted-{label}-face",
                  f"shell {face['shell']} omitted face {key} because the face has no writable topology")] += 1
    region, = model["geometry"]["regions"]
    prefix = "region " + region["id"]
    used = {key for key, pair in topo.sides.items() if any(face["id"] not in omitted for face, _ in pair)}
    solved = topo.edges.keys() - missing
    points = {v for key in solved for v in topo.edges[key]["ends"].values()}
    expected[("region-solid-reduced-to-sheet",
              prefix + " was written as a surface model because its solid shells are incomplete or open")] += 1
    for code, number, message in (
        ("region-edges-recovered", len(solved - used), "edges as wire geometry outside their original topology"),
        ("region-vertices-recovered", len(topo.vertices.keys() - points), "vertices as points after their topology was omitted"),
    ):
        if number:
            expected[(code, f"{prefix} retained {number} {message}")] += 1
    errors = Counter()
    for row in report["export"]["losses"]:
        if row["severity"] not in {"warning", "info"}:
            code = row["code"]["value"]
            require(row["severity"] == "error" and code["namespace"] == "step"
                    and code["kind"] == "topology_not_transferred" and code["code"].startswith("topology."))
            errors[(code["code"][9:], row["message"])] += 1
    counts = report["export"]["census"]["counts"]
    require(errors == expected and counts["ADVANCED_FACE"] == len(topo.faces) - len(omitted)
            and counts["EDGE_CURVE"] == len(solved))


def _recover(model, report):
    geo = model["geometry"]
    body, = geo["bodies"]
    root, = model["model"]["product_definitions"]
    require(root["bodies"] == [body["id"]] and not root["instance_bodies"] and not root["occurrences"])
    unknown = {s["id"] for s in geo["surfaces"] if s["geometry"]["value"]["kind"] == "unknown"}
    counts = report["check_report"]["entity_counts"]
    require(0 < len(unknown) == counts["surfaces_unknown_geometry"] <= 1024)
    topo = NativeTopology(model, counts, allowed_unknown_surfaces=frozenset(unknown))
    frames = _frames(topo)
    wrapped = _split_frame(model, frames)
    limit = None
    if wrapped:
        limit = model["tolerances"]["linear"]
        require(0 < limit <= 1e-6)
    bindings = _match(topo, frames, unknown, trimmed=bool(wrapped))
    require(not wrapped or wrapped in bindings.values())
    procedures = geo["procedural_curves"]
    definitions = {p["curve"]: p["definition"] for p in procedures}
    require(len(definitions) == len(procedures) == counts["procedural_curves"])
    affected, replacements = set(), {}
    max_gap, trim_gap, vertex_gap = 0., 0., 0.
    retained, vertices, extended = Counter(), {}, {}
    for key, edge in topo.edges.items():
        faces = [face["surface"] for face, _ in topo.sides[key]]
        if not unknown.intersection(faces):
            continue
        curve = edge["carrier"]["curve"]
        value, ends = topo.curve(edge), topo.endpoints(edge)
        if curve not in definitions:
            if value["kind"] != "line":
                require(wrapped and value["kind"] == "circle" and value["radius"] > 0)
                require([topo.surfaces[f]["geometry"]["value"]["kind"] for f in faces if f not in bindings] == ["cone"])
                angle = np.asarray(edge["carrier"]["param_range"])[:, None]
                x, y, _ = orientation(value).T
                expected = xyz(value["center"]) + value["radius"] * (np.cos(angle) * x + np.sin(angle) * y)
                require(np.max(np.linalg.norm(expected - ends, axis=1)) < _VERTEX_MM)
            continue
        proc = definitions[curve]
        context = proc["context"]
        require(proc["kind"] == "intersection" and len(context["sides"]) == 2
                and {item["surface"] for item in context["sides"]} == set(faces)
                and context["parameter_range"] == edge["carrier"]["param_range"] and curve not in affected)
        affected.add(curve)
        if value["kind"] == "unknown":
            require(value["record"] == "catia:payload:unknown#brep-stream"
                    and context["parameter_range"] == [0., 1.] and all(f in bindings for f in faces))
            first, second = (frames[bindings[f]] for f in faces)
            replacements[curve], gap = _common_edge(first, second, ends, native_limit=limit)
            max_gap = max(max_gap, gap)
        else:
            require(value["kind"] == "nurbs" and value["poles"]["kind"] == "polynomial")
            poles = np.array([xyz(p) for p in value["poles"]["points"]])
            distance = np.linalg.norm(poles[[0, -1]] - ends, axis=1)
            if distance.max() >= _VERTEX_MM:
                require(wrapped and limit is not None and distance.max() <= _EXTENSION_CAP_MM)
                support, = (f for f in faces if f in bindings)
                fitted = frames[bindings[support]]
                other, = (topo.surfaces[f]["geometry"]["value"] for f in faces if f not in bindings)
                cutter = other["kind"]
                gap = _retained_trim(model["native"]["catia"], fitted, cutter, value,
                                     context["parameter_range"], poles, limit)
                extended[key] = edge, support, other, poles
                retained[cutter] += 1
                trim_gap = max(trim_gap, gap)
                vertex_gap = max(vertex_gap, float(distance.max()))
                for i, side in enumerate(("start", "end")):
                    if distance[i] >= _VERTEX_MM:
                        vertices[edge["ends"][side]] = ends[i]
    evidence = []
    if extended:
        _original_vertices(model["native"]["catia"], vertices)
        evidence = _retained_evidence(model["native"]["catia"], topo, extended)
    _check_losses(model, report, topo, unknown, affected)
    for key, source in bindings.items():
        topo.surfaces[key]["geometry"]["value"] = frames[source][1]
    for key, spline in replacements.items():
        topo.curves[key]["geometry"]["value"] = spline
    result = None
    if any(topo.curve(e)["kind"] == "unknown" for e in topo.edges.values()):
        result = recover_intersections(topo, procedures)
        require(result["surface_pairs"] == {"cylinder-cylinder": result["resolved_carriers"]})
    return {
        "method": "native_ruled_surface_boundaries", "bound_surfaces": len(bindings),
        "shared_spline_edges": len(replacements), "max_control_point_gap_mm": max_gap,
        "affected_intersections": len(affected), "analytic_intersections": result,
        "wrapped_a5_frame": wrapped, "native_linear_limit_mm": limit,
        "retained_extended_trims": dict(retained), "retained_trim_bound_mm": trim_gap,
        "original_endpoint_gap_mm": vertex_gap,
        **({"trim_endpoint_evidence": evidence, "original_extension_cap_mm": _EXTENSION_CAP_MM,
            "trim_warning": (f"已保留原生曲线的延伸段，原始端点与顶点最大差为 {vertex_gap:.7f} 毫米。"
                             "实际裁切点已按局部参数记录核对，请复核对应边及加工尺寸。")} if evidence else {}),
        "approximate": True, "geometry_equivalence_verified": False,
    }


def recover_ruled(model: dict, report: dict) -> dict | None:
    """Leave the input untouched if any frame, edge or report entry is unproven."""
    try:
        candidate = {**model, "geometry": deepcopy(model["geometry"])}
        with np.errstate(all="raise"):
            result = _recover(candidate, report)
    except _ERRORS:
        return None
    model["geometry"] = candidate["geometry"]
    return result


def _native_signature(value):
    rows = tuple(tuple(tuple(xyz(p)) for p in row) for row in value["poles"]["rows"])
    return rows, tuple(value["u_knots"]), tuple(value["v_knots"])


def _step_signature(shell, key):
    from .catia_auxiliary import _args, _items

    args = _args(shell.rhs[key], "B_SPLINE_SURFACE_WITH_KNOTS")
    require(len(args) == 13 and args[:3] == ["''", "5", "1"]
            and args[4:8] == [".UNSPECIFIED.", ".F.", ".F.", ".U."] and args[-1] == ".UNSPECIFIED.")
    rows = tuple(tuple(tuple(shell.vector(int(ref[1:]), "CARTESIAN_POINT")) for ref in _items(row))
                 for row in _args(args[3], ""))
    knots = []
    for i in range(2):
        mult = list(map(int, _args(args[8 + i], "")))
        values = list(map(float, _args(args[10 + i], "")))
        require(len(mult) == len(values) and all(0 < m <= 6 for m in mult))
        knots.append(tuple(t for m, t in zip(mult, values) for _ in range(m)))
    return rows, *knots


def _separate(model, raw, report):
    from .catia_periodic import _Shell

    counts = report["check_report"]["entity_counts"]
    topo = NativeTopology(model, counts)
    frames = _frames(topo)
    shell = _Shell(raw, counts["faces"])
    census = report["export"]["census"]["counts"]
    output, = report["written_outputs"]
    require(output["sha256"] == sha256(raw).hexdigest() and len(shell.rhs) == output["entities"])
    require(not any(shell.ids[k] for k in ("OPEN_SHELL", "SHELL_BASED_SURFACE_MODEL", "GEOMETRIC_CURVE_SET")))
    group, = shell.ids["GEOMETRIC_SET"]
    items = shell.refs[group]
    require(len(items) == len(set(items)) and shell.rhs[group] == "GEOMETRIC_SET('',(" +
            ",".join(f"#{n}" for n in items) + "))")
    splines = shell.ids["B_SPLINE_SURFACE_WITH_KNOTS"]
    supports = splines.intersection(items)
    curves = [k for k in items if k not in supports]
    require(curves and set(curves) == shell.ids["TRIMMED_CURVE"]
            and len(splines) == census["B_SPLINE_SURFACE_WITH_KNOTS"])
    bound = [s for s in shell.surface.values() if s in splines]
    require(Counter(bound) == Counter(splines - supports))
    actual = Counter(_native_signature(v) for _, v in frames.values())
    used = Counter(_native_signature(topo.surface(f)) for f in topo.faces.values()
                   if topo.surface(f)["kind"] == "nurbs")
    available = actual.copy()
    wrapped = _split_frame(model, frames)
    if wrapped:
        signature = _native_signature(frames[wrapped][1])
        require(used[signature] == 1 and signature not in actual)
        available[signature] += 1
    require(used and not (used - available) and actual == Counter(_step_signature(shell, k) for k in supports)
            and used == Counter(_step_signature(shell, k) for k in bound))
    # Preserve the complete original geometric set, including every A5
    # surface, in DATA. A separate set of the *same* curves is the only
    # auxiliary geometry exposed in the solid's active representation.
    links = [k for k, refs in shell.refs.items() if group in refs]
    rep, = links
    require(shell.kind[rep] == "SHAPE_REPRESENTATION" and shell.refs[rep][0] == group)
    extra = max(shell.rhs) + 1
    line = shell.lines[rep]
    require(shell.rows[line].count(f"(#{group})") == 1)
    shell.rows[line] = shell.rows[line].replace(f"(#{group})", f"(#{extra})")
    shell.rows.insert(shell.end, f"#{extra} = GEOMETRIC_CURVE_SET('',(" +
                      ",".join(f"#{k}" for k in curves) + "));\n")
    return "".join(shell.rows).encode("ascii"), {
        "method": "native_a5_support_inventory", "bound_frame_copies": len(bound) - int(bool(wrapped)),
        "bound_wrapped_frames": int(bool(wrapped)),
        "unbound_supports": sum((available - used).values()), "preserved_curves": len(curves),
        "retained_step_set": group, "original_step_sha256": output["sha256"],
        "geometry_equivalence_verified": False,
    }


def finalize_ruled_step(model: dict, source_step: Path, output_step: Path, report: dict) -> dict | None:
    """Separate A5 supports from product geometry in the private verification stage."""
    if output_step.exists() or output_step.is_symlink():
        raise FileExistsError(output_step)
    try:
        require(source_step.stat().st_size <= 16 * 1024**2)
        result, info = _separate(model, source_step.read_bytes(), report)
    except _ERRORS:
        return None
    with output_step.open("xb") as stream:
        stream.write(result)
    return info
