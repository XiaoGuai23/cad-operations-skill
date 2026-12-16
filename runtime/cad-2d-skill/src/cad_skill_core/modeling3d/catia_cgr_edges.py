"""Analytic CATIA supports for a fully evidenced oriented CGR boundary graph.

No chord interpolation is used for curved supports. The ordered CGR samples
select a branch, then independently constrain its orientation and residual.
"""

from __future__ import annotations

from collections import Counter
import math
import re

import numpy as np

from .catia_intersections import _fit, _intersection
from .catia_topology import axis, frame, require, xyz

_ENDPOINT_MM = 2e-5
_MAX_MM = 1e-4


def _vector(p):
    return dict(zip("xyz", p.tolist()))


def _table(rows, prefix):
    answer = {}
    for row in rows:
        source = row.get("source_object", {})
        label = source.get("object_id", "")
        if not label.startswith(prefix):
            continue
        suffix = label[len(prefix):]
        require(re.fullmatch("[0-9a-f]{6,8}", suffix) and source["format"] == "catia" and not source["instance_path"])
        key = int(suffix, 16)
        require(key not in answer)
        if "geometry" in row:
            require(row["geometry"]["kind"] == "solved")
        answer[key] = row
    return answer


def _half_ulp(coords):
    """One half of the supplied binary32 quantization interval, by coordinate."""
    values = np.float32(coords)
    require(np.isfinite(values).all())
    return np.where(values.astype(float) == coords, np.abs(np.spacing(values).astype(float)) / 2, 0.)


def _limits(points, supports):
    # A stored vertex and the reference positions of its analytic carriers
    # may have been rounded independently in the native stream.
    bound = _half_ulp(points)
    for support in supports:
        if support["kind"] != "unknown":
            bound += _half_ulp(xyz(support.get("origin", support.get("center"))))
    return np.clip(np.linalg.norm(bound, axis=1), _ENDPOINT_MM, _MAX_MM)


def _face(face, row):
    value = row["geometry"]["value"]
    payload = bytes.fromhex(face["payload"])
    kind = value["kind"]
    if kind == "unknown":
        require(not payload)
    elif kind == "plane":
        require(payload == b"32")
        require(np.linalg.norm(axis(value["normal"]) - np.asarray(face["mesh_plane_normal"])) <= 1e-6)
    elif kind == "sphere":
        require(payload[:2] == b"35" and len(payload) == 18 and 0 < value["radius"] < math.inf)
        stored = np.frombuffer(payload[2:], dtype=">f4")
        require(np.isfinite(stored).all())
        require(np.array_equal(np.float32(np.r_[xyz(value["center"]), value["radius"]]), stored))
    else:
        require(kind in ("cone", "cylinder"))
        require(payload[:2] == (b"34" if kind == "cone" else b"33") and len(payload) == 26)
        stored = np.frombuffer(payload[2:], dtype=">f4")
        require(np.isfinite(stored).all())
        # CGR stores the first two axis components and encodes the sign
        # of the third in the sign of the radius or half angle.
        direction = axis(value["axis"])
        require(np.array_equal(np.float32(direction[:2]), stored[3:5]))
        require(np.array_equal(xyz(value["origin"]), stored[:3]) and direction[2] * stored[5] >= 0)
        if kind == "cone":
            require(0 < value["half_angle"] < math.pi / 2 and value["radius"] == 0 and value["ratio"] == 1)
        require(abs(float(stored[5])) == value.get("half_angle", value["radius"]) > 0)
    return value


def _on_support(points, value):
    kind = value["kind"]
    if kind == "unknown":
        return
    if kind == "plane":
        error = abs((points - xyz(value["origin"])) @ axis(value["normal"]))
    elif kind == "sphere":
        error = abs(np.linalg.norm(points - xyz(value["center"]), axis=1) - value["radius"])
    else:
        local = (points - xyz(value["origin"])) @ frame(value)
        r = np.linalg.norm(local[:, :2], axis=1)
        if kind == "cone":
            angle = value["half_angle"]
            require(np.min(local[:, 2]) >= -_ENDPOINT_MM)
            error = abs(r * math.cos(angle) - local[:, 2] * math.sin(angle))
        else:
            error = abs(r - value["radius"])
    require(np.all(error <= _limits(points, [value])))


def _angles(x, y):
    require(len(x) >= 3 and np.min(np.hypot(x, y)) > 1e-8)
    theta = np.unwrap(np.arctan2(y, x))
    step = np.diff(theta)
    require(np.all(step > 1e-9) or np.all(step < -1e-9))
    require(np.max(abs(step)) < math.pi / 2 and abs(theta[-1] - theta[0]) < math.tau - 1e-8)
    return theta


def _line(points, existing):
    require(len(points) == 2)
    if existing is None:
        start = points[0]
        direction = points[1] - start
        length = np.linalg.norm(direction)
        require(length > _ENDPOINT_MM)
        direction = direction / length
    else:
        require(existing["kind"] == "line")
        start, direction = xyz(existing["origin"]), axis(existing["direction"])
        if (points[1] - points[0]) @ direction < 0:
            direction = -direction
    params = (points - start) @ direction
    require(params[1] - params[0] > _ENDPOINT_MM)
    result = {"kind": "line", "origin": _vector(start), "direction": _vector(direction)}
    return result, params.tolist(), start + params[:, None] * direction


def _conic(points, center, z, u, a, b):
    require(a >= b > 0 and abs(z @ u) < 1e-9)
    v = np.cross(z, u)
    theta = _angles((points - center) @ u / a, (points - center) @ v / b)
    if theta[-1] < theta[0]:
        z, v, theta = -z, -v, -theta
    values = center + a * np.cos(theta)[:, None] * u + b * np.sin(theta)[:, None] * v
    low = float(theta[0] % math.tau)
    high = float(low + theta[-1] - theta[0])
    curve = {"center": _vector(center), "axis": _vector(z)}
    if a == b:
        curve.update(kind="circle", radius=a, ref_direction=_vector(u))
    else:
        curve.update(kind="ellipse", major_radius=a, minor_radius=b, major_direction=_vector(u))
    return curve, [low, high], values


def _ellipse(cyl, plane_origin, n, points):
    r, z, o = cyl["radius"], axis(cyl["axis"]), xyz(cyl["origin"])
    projection = n @ z
    require(1e-6 < abs(projection) < 1 - 1e-10)
    center = o + ((plane_origin - o) @ n / projection) * z
    u = z - projection * n
    return _conic(points, center, n, u / np.linalg.norm(u), float(r / abs(projection)), r)


def _bisector(cyl, other, points, limits):
    """Two equal cylinders with intersecting axes meet in two bisector ellipses."""
    a, b = axis(cyl["axis"]), axis(other["axis"])
    p, q = xyz(cyl["origin"]), xyz(other["origin"])
    require(abs(a @ b) < 1. - 1e-8)
    t, s = np.linalg.lstsq(np.column_stack((a, -b)), q - p, rcond=None)[0]
    center = p + t * a
    require(np.linalg.norm(center - q - s * b) < 1e-8)
    normals = [(a + sign * b) / np.linalg.norm(a + sign * b) for sign in (-1., 1.)]
    normal, = [n for n in normals if np.all(abs((points - center) @ n) <= limits)]
    return _ellipse(cyl, center, normal, points)


def _crossing(cyl, other, points):
    """Solve the second cylinder's quadratic on each ruling of the first."""
    center, r, rotation = xyz(cyl["origin"]), cyl["radius"], frame(cyl)
    local = (points - center) @ rotation
    angles = _angles(local[:, 0], local[:, 1])
    span = angles[-1] - angles[0]

    def lines(t):
        u = angles[0] + t * span
        radial = np.cos(u)[:, None] * rotation[:, 0] + np.sin(u)[:, None] * rotation[:, 1]
        return center + r * radial, np.broadcast_to(rotation[:, 2], radial.shape)

    section = _intersection(lines, other, points[[0, -1]], _ENDPOINT_MM)
    values = section((angles - angles[0]) / span)
    spline, residual = _fit(section, [0., 1.])
    return (spline, [0., 1.], values), residual


def recover_cgr_edges(model: dict, graph: dict, arrays: dict, *, native_cylinders=None) -> tuple[dict, dict]:
    """Use a verified source CADIR and its native CGR. Leave unknown-face intersections to their owner."""
    require(model["units"]["length"] == "millimeter" and model["units"]["angle"] == "radian")
    g = model["geometry"]
    supports = _table(g["curves"], "cgm-edge-support:")
    vertices = _table(g["points"], "cgm-vertex:")
    faces = _native_faces(model, graph)
    exact = {}
    if native_cylinders:
        verified, report = prefer_native_cylinders(model, graph)
        pcurves = {p["id"]: p for p in model["native"]["catia"]["consolidated_pcurves"]}
        for i, value in native_cylinders.items():
            require(verified[i] == value)
            faces[i] = value
        for row in report["frames"]:
            if row["face"] in native_cylinders:
                p = pcurves[row["plane_pcurve"]]["points"]
                ends = np.array([p[-1], p[0]] if row["reversed"] else [p[0], p[-1]])
                exact[row["edge"]] = np.c_[ends, np.full(2, xyz(faces[row["plane_face"]]["origin"])[2])]
    points = np.asarray([xyz(vertices.pop(v["tag"])["position"]) for v in graph["vertices"]])
    require(not vertices and np.array_equal(points, arrays["points"]))
    require(np.array_equal(points, np.float32(points).astype(float)))
    offsets, indices = arrays["line_offsets"], arrays["line_indices"]
    require(all(v.ndim == 1 and v.dtype.kind in "iu" for v in (offsets, indices)))
    require(2 <= len(indices) <= 600000 and 1 <= len(graph["edges"]) <= 50000)
    require(len(offsets) == len(graph["edges"]) + 1 and offsets[0] == 0 and offsets[-1] == len(indices))
    require(np.max(offsets) <= len(indices) and np.all(np.diff(offsets.astype(np.int64)) >= 2))
    require(np.min(indices) >= 0 and np.max(indices) < len(arrays["xyz"]))
    require(arrays["xyz"].shape == (len(arrays["xyz"]), 3) and np.isfinite(arrays["xyz"]).all())
    curves, counts = {}, Counter()
    max_endpoint = max_error = max_fit = 0.
    elevated = []
    for i, edge in enumerate(graph["edges"]):
        require(i == edge["index"] and len(edge["faces"]) == len(set(edge["faces"])) == 2)
        require(len(edge["vertices"]) == len(set(edge["vertices"])) == 2)
        require(all(type(j) is int and 0 <= j < len(faces) for j in edge["faces"]))
        require(all(type(j) is int and 0 <= j < len(points) for j in edge["vertices"]))
        pts = arrays["xyz"][indices[offsets[i]:offsets[i + 1]]]
        require(np.array_equal(points[edge["vertices"]], pts[[0, -1]]))
        require(np.isfinite(pts).all() and np.array_equal(pts, np.float32(pts).astype(float)))
        row = supports.pop(edge["tag"], None)
        native = row["geometry"]["value"] if row else None
        data = bytes.fromhex(edge["payload"])
        f, h = [faces[j] for j in edge["faces"]]
        origins = [f, h]
        if data == b"36":
            result = _line(pts, native)
        elif data[:2] == b"37":
            require(len(data) == 18 and native and native["kind"] == "circle")
            center, matrix, radius = xyz(native["center"]), frame(native), native["radius"]
            require(np.array_equal(np.r_[center, radius], np.frombuffer(data[2:], dtype=">f4")))
            result = _conic(pts, center, matrix[:, 2], matrix[:, 0], radius, radius)
            origins = [native]
        else:
            require(not data and native is None)
            if "unknown" in (f["kind"], h["kind"]):
                continue
            if f["kind"] == "plane":
                f, h = h, f
            require(f["kind"] == "cylinder")
            if h["kind"] == "plane":
                measured = pts
                if i in exact:
                    ends = exact.pop(i)
                    require(np.array_equal(np.float32(ends), pts[[0, -1]]))
                    measured = pts.astype(float, copy=True)
                    measured[[0, -1]] = ends
                result = _ellipse(f, xyz(h["origin"]), axis(h["normal"]), measured)
                if measured is not pts:
                    require(np.max(abs(result[2][[0, -1]] - ends)) < 1e-9)
            else:
                require(h["kind"] == "cylinder")
                if f["radius"] == h["radius"]:
                    result = _bisector(f, h, pts, _limits(pts, origins))
                else:
                    require(counts["nurbs"] < 256)
                    a, b = sorted((f, h), key=lambda s: s["radius"], reverse=True)
                    result, fit = _crossing(a, b, pts)
                    max_fit = max(max_fit, fit)
        _on_support(pts, f)
        _on_support(pts, h)
        value, bounds, observed = result
        errors = np.linalg.norm(pts - observed, axis=1)
        limits = _limits(pts, origins)
        require(np.all(errors <= limits))
        max_error = max(max_error, float(errors.max()))
        endpoint = float(errors[[0, -1]].max())
        max_endpoint = max(max_endpoint, endpoint)
        if endpoint > _ENDPOINT_MM:
            elevated.append({"edge": i, "endpoint_error_mm": endpoint, "limit_mm": float(limits[[0, -1]].max())})
        counts[value["kind"]] += 1
        curves[i] = (value, bounds)
    require(not supports and not exact)
    return curves, {"method": "native_analytic_edge_supports", "counts": dict(counts),
                    "resolved_edges": len(curves), "max_endpoint_error_mm": max_endpoint,
                    "max_sample_error_mm": max_error, "max_spline_error_mm": max_fit,
                    "approximate": bool(counts["nurbs"]), "binary32_endpoint_checks": elevated}


def _frames(native, marker, size):
    """Scan complete FinJPL blocks, keeping offsets into the original document."""
    total = count = 0
    for block in native["finjpl_segments"]:
        total += len(block["data"])
        require(total <= 128 * 1024 * 1024 and type(block["byte_offset"]) is int and block["byte_offset"] >= 0)
        raw = bytes.fromhex(block["data"])
        require(len(raw) == block["byte_len"])
        for match in re.finditer(re.escape(marker), raw):
            count += 1
            require(count <= 50000 and match.end() + size <= len(raw))
            yield block["byte_offset"] + match.start(), raw[match.end():match.end() + size]


def _native_faces(model, graph):
    require(model["units"]["length"] == "millimeter" and model["units"]["angle"] == "radian")
    supports = _table(model["geometry"]["surfaces"], "cgm-carrier:")
    faces = [_face(face, supports.pop(face["tag"])) for face in graph["faces"]]
    require(not supports)
    return faces


def _trim_edges(graph, face, loop):
    """A simple ring with one rim and one opposite section connected by two rulings."""
    require(len(loop) == 4 and len({u for u, _, _ in loop}) == 4)
    require(len({e for _, _, e in loop}) == 4)
    edges = {}
    for j, (u, v, eid) in enumerate(loop):
        require(0 <= u < len(graph["vertices"]) and v == loop[(j + 1) % 4][0])
        require(0 <= eid < len(graph["edges"]))
        edge = graph["edges"][eid]
        require(face in edge["faces"] and set(edge["vertices"]) == {u, v})
        edges[eid] = edge
    rim, = [i for i, e in edges.items() if e["payload"].startswith("3337")]
    cut, = [i for i, e in edges.items() if not e["payload"]]
    require(set(edges[rim]["vertices"]).isdisjoint(edges[cut]["vertices"]))
    require(all(e["payload"] == "3336" for i, e in edges.items() if i not in (rim, cut)))
    return edges, rim, cut


def _rim_frames(native):
    """Index positive-radius B2 cone frames by their stored binary32 image."""
    records = {}
    for offset, raw in _frames(native, bytes.fromhex("b20329b805"), 23 * 8):
        values = np.frombuffer(raw, dtype="<f8")
        if not np.isfinite(values).all():
            continue
        center, n, radius = values[:3], values[9:12], values[13]
        angle = math.pi / 2 - values[12]
        if not (1e-6 < angle < math.pi / 2 and 0 < radius < 1e7 and 0 < values[15] - values[14] < math.pi):
            continue
        require(np.max(abs(values[:12])) < 1e8)
        tip = center - n * radius / math.tan(angle)
        key = tuple(np.float32(np.r_[tip, n, angle]).astype(float))
        require(key not in records)
        records[key] = (offset, values, tip, angle)
    return records


def prefer_native_cones(model: dict, graph: dict) -> tuple[dict, dict]:
    """Recover the full precision of a cone when both its apex and reference rim identify the frame."""
    records = _rim_frames(model["native"]["catia"])
    supports = _native_faces(model, graph)
    payloads = Counter(f["payload"] for f in graph["faces"])
    recovered, evidence = {}, []
    for i, face in enumerate(graph["faces"]):
        native = supports[i]
        if native["kind"] != "cone":
            continue
        key = tuple(np.r_[xyz(native["origin"]), axis(native["axis"]), native["half_angle"]])
        if key not in records:
            continue
        require(payloads[face["payload"]] == 1)
        offset, values, apex, angle = records.pop(key)
        center, x, y, z = values[:3], values[3:6], values[6:9], values[9:12]
        matrix = np.asarray([x, y, z])
        require(np.max(abs(matrix @ matrix.T - np.eye(3))) < 1e-10 and np.linalg.det(matrix) > 0)
        require(np.array_equal(z, axis(native["axis"])))
        radius, lo, hi, first, last = values[13:18]
        require(values[21] <= lo < hi <= values[22] and first < last and first <= 0 <= last)
        loop, = face["outward_loops"]
        edges, rim, _ = _trim_edges(graph, i, loop)
        encoded = np.frombuffer(bytes.fromhex(edges[rim]["payload"])[2:], dtype=">f4")
        require(np.array_equal(encoded, np.float32(np.r_[center, radius])))
        errors = []
        angles = {}
        for u, _, _ in loop:
            p = np.asarray(graph["vertices"][u]["xyz"])
            coords = matrix @ (p - center)
            slant = coords[2] / math.cos(angle)
            require(first - _ENDPOINT_MM <= slant <= last + _ENDPOINT_MM)
            r = radius + slant * math.sin(angle)
            require(r > 0)
            distances = [np.linalg.norm(coords[:2] - r * np.array([math.cos(t), math.sin(t)]))
                         for t in (lo, hi)]
            require(min(distances) < _ENDPOINT_MM < max(distances))
            errors.append(float(min(distances)))
            angles[u] = int(np.argmin(distances))
            if u in edges[rim]["vertices"]:
                require(abs(slant) < _ENDPOINT_MM)
        require(all((angles[u] == angles[v]) == (edges[e]["payload"] == "3336") for u, v, e in loop))
        recovered[i] = {**native, "origin": _vector(apex), "half_angle": angle}
        evidence.append({"face": i, "frame_offset": offset, "rim_edge": rim, "max_corner_error_mm": max(errors)})
    return recovered, {"method": "native_b2_reference_cones", "frames": evidence}


def _cylinder_frames(native):
    """Cylinders with layout 0x72 and compressed basis (X.x, X.z, Y.x, Y.y, Y.z)."""
    frames = {}
    for offset, raw in _frames(native, bytes.fromhex("b2032872"), 115):
        if raw[25] != 2 or raw[106] != 3:
            continue
        origin = np.frombuffer(raw, dtype="<f8", count=3, offset=1)
        a, b, c, d, e, r, lo, hi, v0, v1 = np.frombuffer(raw, dtype="<f8", count=10, offset=26)
        x = np.array([a, 0., b])
        y = np.array([c, d, e])
        if not (0 < r < 1e7 and 0 < hi - lo < math.pi * r and -1e8 < v0 < v1 < 1e8):
            continue
        require(np.max(abs(origin)) < 1e8 and np.max(abs(np.r_[x, y])) <= 1)
        z = np.cross(x, y)
        basis = np.stack((x, y, z))
        require(np.max(abs(basis @ basis.T - np.eye(3))) < 1e-10)
        key = tuple(np.float32(np.r_[origin, z[:2], math.copysign(r, z[2])]).astype(float))
        require(key not in frames)
        frames[key] = (offset, origin, x, y, z, r, lo, hi, v0, v1)
    return frames


def _station_pairs(native):
    """Index pairs by the plane endpoints, never by record adjacency."""
    by_knots, pairs = {}, {}
    curves = native["consolidated_pcurves"]
    require(len(curves) <= 50000 and len({p["id"] for p in curves}) == len(curves))
    for p in curves:
        k = p["knots"]
        if not (p["degree"] == 5 and p["extrapolation_sites"] == 0 and 3 <= len(k) <= 1024
                and p["range"] == [k[0], k[-1]] and np.isfinite(k).all() and np.all(np.diff(k) > 0)):
            continue
        require(len(p["points"]) == len(p["first_derivatives"]) == len(k))
        for data in (p["points"], p["first_derivatives"]):
            require(np.shape(data) == (len(k), 2) and np.max(abs(np.asarray(data))) < 1e8)
        by_knots.setdefault(tuple(k), []).append(p)
    for group in by_knots.values():
        if len(group) < 2:
            continue
        for p in group:
            ends = np.asarray([p["points"][0], p["points"][-1]])
            key = tuple(np.float32(ends).ravel())
            pairs.setdefault(key, []).append((p, group))
            require(len(pairs[key]) <= 32)
    return pairs


def _station_match(pairs, points, cylinder):
    """Check both maps and their first derivatives at every common native station."""
    _, origin, x, y, z, r, lo, hi, v0, v1 = cylinder
    matches = []
    for reverse in (False, True):
        key = tuple(points[::-1 if reverse else 1, :2].ravel())
        for plane, group in pairs.get(key, ()):
            require(len(group) <= 32)
            for pc in group:
                if pc is plane:
                    continue
                u, v = np.array(pc["points"]).T
                if not (min(u[0], u[-1]) == lo and max(u[0], u[-1]) == hi):
                    continue
                if not (np.all(np.diff(u) > 0) or np.all(np.diff(u) < 0)):
                    continue
                if not (v0 <= v.min() <= v.max() <= v1):
                    continue
                sine, cosine = np.sin(u[:, None] / r), np.cos(u[:, None] / r)
                locus = origin + r * (cosine * x + sine * y) + v[:, None] * z
                du, dv = np.array(pc["first_derivatives"]).T
                velocity = du[:, None] * (cosine * y - sine * x) + dv[:, None] * z
                error = np.linalg.norm(locus - np.c_[plane["points"], np.full(len(u), points[0, 2])], axis=1)
                speed_error = np.linalg.norm(velocity - np.c_[plane["first_derivatives"], np.zeros(len(u))], axis=1)
                if error.max() < 1e-9 and speed_error.max() < 1e-10 and np.all(du * np.sign(u[-1] - u[0]) > 1e-8):
                    matches.append({"plane_pcurve": plane["id"], "cylinder_pcurve": pc["id"],
                                    "reversed": reverse, "max_station_error_mm": float(error.max())})
    require(len(matches) <= 1)
    return matches[0] if matches else None


def prefer_native_cylinders(model: dict, graph: dict) -> tuple[dict, dict]:
    """Identify full precision cylindrical fillets between an equator and a plane section."""
    native = model["native"]["catia"]
    frames, pairs = _cylinder_frames(native), _station_pairs(native)
    supports = _native_faces(model, graph)
    payloads = Counter(f["payload"] for f in graph["faces"])
    used = set()
    recovered, evidence = {}, []
    for i, face in enumerate(graph["faces"]):
        if supports[i]["kind"] != "cylinder" or len(face["outward_loops"]) != 1:
            continue
        key = tuple(np.frombuffer(bytes.fromhex(face["payload"])[2:], dtype=">f4"))
        if key not in frames:
            continue
        loop, = face["outward_loops"]
        require(all(type(eid) is int and 0 <= eid < len(graph["edges"]) for _, _, eid in loop))
        if sorted(graph["edges"][e]["payload"][:4] for _, _, e in loop) != ["", "3336", "3336", "3337"]:
            continue
        edges, arc, cut = _trim_edges(graph, i, loop)
        adjacent = {}
        for eid, edge in edges.items():
            adjacent[eid], = [j for j in edge["faces"] if j != i]
            require(0 <= adjacent[eid] < len(supports))
        sphere, plane = supports[adjacent[arc]], supports[adjacent[cut]]
        if sphere["kind"] != "sphere" or plane["kind"] != "plane" or not np.array_equal(axis(plane["normal"]), [0, 0, 1]):
            continue
        ends = np.array([graph["vertices"][k]["xyz"] for k in edges[cut]["vertices"]])
        require(np.all(ends[:, 2] == xyz(plane["origin"])[2]))
        match = _station_match(pairs, ends, frames[key])
        if not match:
            continue
        require(payloads[face["payload"]] == 1)
        ids = {match["plane_pcurve"], match["cylinder_pcurve"]}
        require(used.isdisjoint(ids))
        used.update(ids)
        offset, origin, x, y, z, radius, lo, hi, v0, v1 = frames.pop(key)
        center = xyz(sphere["center"])
        require(np.linalg.norm(np.cross(center - origin, z)) < 1e-9 and abs(sphere["radius"] - radius) < 1e-9)
        require(v0 <= (center - origin) @ z <= v1)
        rim = np.frombuffer(bytes.fromhex(edges[arc]["payload"])[2:], dtype=">f4")
        require(np.array_equal(rim, np.float32(np.r_[center, radius])))
        angles = np.array([lo, hi])[:, None] / radius
        ends = np.float32(center + radius * (np.cos(angles) * x + np.sin(angles) * y))
        stored = np.array([graph["vertices"][k]["xyz"] for k in edges[arc]["vertices"]])
        require(np.array_equal(ends, stored) != np.array_equal(ends[::-1], stored))
        recovered[i] = {"kind": "cylinder", "origin": _vector(origin), "radius": float(radius),
                        "axis": _vector(z), "ref_direction": _vector(x)}
        evidence.append({"face": i, "edge": cut, "plane_face": adjacent[cut], "sphere_face": adjacent[arc],
                         "frame_offset": offset, **match})
    return recovered, {"method": "native_b2_cylinder_pcurve_pairs", "frames": evidence}
