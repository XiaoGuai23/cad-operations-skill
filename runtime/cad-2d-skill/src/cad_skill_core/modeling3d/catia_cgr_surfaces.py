"""Cross-bind native CATIA construction records to the directed CGR boundary graph.

Only exact standard B-rep vertices and native FINJPL records supply coordinates.
CGR contributes tag identity and coedge directions. No triangle, display normal
or polyline sample is used to construct or adjust a support.
"""

from __future__ import annotations

from collections import defaultdict
import math
import struct

import numpy as np

from .catia_cgr_edges import _limits, _table
from .catia_rolling_ball import (
    _Jet, _coord, _distance, _evaluate, _fit_curve, _spans, _station,
)
from .catia_topology import require, xyz


# Maximum measurement discrepancy allowed for binary32 standard vertices.
# A larger discrepancy on a fitted support needs its own source certificate.
_VERTEX_MM = 5e-5
_MAX_SOURCE_MM = 1e-3
_MAX_JETS = 64
_MAX_EDGES = 4096


def _value(row):
    require(row["geometry"]["kind"] == "solved")
    return row["geometry"]["value"]


class _Frames:
    """Address CGM frames by absolute file offset inside intact FINJPL segments."""

    def __init__(self, native):
        self.segments = []
        last, total = 0, 0
        require(0 < len(native["finjpl_segments"]) <= 256)
        for record in sorted(native["finjpl_segments"], key=lambda z: z["byte_offset"]):
            offset, length = record["byte_offset"], record["byte_len"]
            total += length
            require(0 < length and total <= 32 << 20 and offset >= last)
            require(len(record["data"]) == length * 2)
            buf = bytes.fromhex(record["data"])
            require(len(buf) == length)
            self.segments.append((offset, buf))
            last = offset + length

    def take(self, offset, count):
        require(0 < count <= 65536)
        for base, buf in self.segments:
            start = offset - base
            if 0 <= start and start + count <= len(buf):
                return buf[start:start + count]
        raise ValueError("CGM record outside its FINJPL segment")

    def packet(self, offset, code):
        head = self.take(offset, 8)
        require(head[0] in (0xA5, 0xB2) and head[1:3] == bytes([3, code]))
        if head[0] == 0xA5:
            size = 8 + struct.unpack_from("<I", head, 3)[0]
        else:
            size = 5 + head[3]
        return self.take(offset, size)

    def offsets(self, key):
        count = 0
        for base, buf in self.segments:
            start = buf.find(key)
            while start >= 0:
                count += 1
                require(count <= 2048)
                yield base + start
                start = buf.find(key, start + 1)


def _index(records, key):
    result = {row[key]: row for row in records}
    require(len(result) == len(records))
    return result


class _Source:
    def __init__(self, model, graph, arrays):
        require(model["ir_version"] == "11" and model["fragment"] is False and model["scope"]["model"] is True)
        require(model["units"]["length"] == "millimeter" and model["units"]["angle"] == "radian")
        primary = model["source"]["identity"]["dialects"]["primary"]
        require(primary["dialect"] == "catia:standard-nested" and primary["admission"]["kind"] == "admitted")
        require(graph["orientation_source"] == "exact_directed_triangle_boundary_cancellation")
        self.native = model["native"]["catia"]
        self.geometry = geo = model["geometry"]
        self.frames = _Frames(self.native)
        vertices, self.faces, self.edges = (graph[k] for k in ("vertices", "faces", "edges"))
        require(0 < len(self.edges) <= _MAX_EDGES)
        for rows in (vertices, self.faces, self.edges):
            require(0 < len(rows) <= _MAX_EDGES and len(_index(rows, "tag")) == len(rows))
            require(all(i == r["index"] for i, r in enumerate(rows)))
        by_tag = _table(geo["points"], "cgm-vertex:")
        require(len(by_tag) == len(vertices))
        self.xyz = np.asarray([xyz(by_tag[v["tag"]]["position"]) for v in vertices])
        require(np.array_equal(self.xyz, [v["xyz"] for v in vertices]))
        require(np.array_equal(self.xyz, arrays["points"]) and np.array_equal(self.xyz, np.float32(self.xyz)))
        by_tag = _table(geo["surfaces"], "cgm-carrier:")
        require(len(by_tag) == len(self.faces))
        self.supports = [_value(by_tag[f["tag"]]) for f in self.faces]
        self.unknown = {i for i, s in enumerate(self.supports) if s["kind"] == "unknown"}
        require(0 < len(self.unknown) <= _MAX_JETS * 2)
        self.incident = set()
        for f in self.unknown:
            require(not self.faces[f]["payload"] and len(self.faces[f]["outward_loops"]) == 1)
            loop = self.loop(f)
            require(len(loop) in (3, 4) and len({a for a, _, _ in loop}) == len(loop))
            for i, (a, b, e) in enumerate(loop):
                require(0 <= a < len(vertices) and b == loop[(i + 1) % len(loop)][0])
                require(0 <= e < len(self.edges))
                edge = self.edges[e]
                require(f in edge["faces"] and len(set(edge["faces"])) == len(edge["faces"]) == 2)
                require(edge["forward_face"] in edge["faces"])
                require(edge["vertices"] == ([a, b] if edge["forward_face"] == f else [b, a]))
                opposite = self.faces[self.other(f, e)]["outward_loops"]
                require(sum(loop.count([b, a, e]) for loop in opposite) == 1)
                self.incident.add(e)
        self.chart_maps = list(self.frames.offsets(bytes.fromhex("a50325")))
        self.curves = _index(geo["curves"], "id")
        self.named = _table(geo["curves"], "cgm-edge-support:")
        self.parameters = _index(self.native["consolidated_parameter_points"], "byte_offset")
        self.pcs = _index(self.native["consolidated_pcurves"], "byte_offset")
        self.relations = self.native["consolidated_domain_relations"]
        require(max(len(self.pcs), len(self.parameters), len(self.relations)) <= 8192)

    def loop(self, face):
        return self.faces[face]["outward_loops"][0]

    def other(self, face, edge):
        other, = [i for i in self.edges[edge]["faces"] if i != face]
        require(0 <= other < len(self.faces))
        return other

    def endpoints(self, edge):
        return self.xyz[self.edges[edge]["vertices"]]

    def edge_of(self, face, a, b):
        edge, = [e for x, y, e in self.loop(face) if {a, b} == {x, y}]
        return edge

    def vertices(self, pts, tol):
        distances = np.linalg.norm(pts[:, None] - self.xyz[None], axis=-1)
        require(np.all((distances < tol).sum(axis=1) == 1))
        return distances.argmin(axis=1).tolist(), float(distances.min(axis=1).max())

    def relation(self, domain, after=None):
        row, = [r for r in self.relations if r["data"]["kind"] == "domain25"
                and r["data"]["source"]["range"] == domain
                and (after is None or r["byte_offset"] == after)]
        info = row["data"]
        data = self.frames.packet(row["byte_offset"], 0x25)
        require(data[0] == 0xB2 and data[5:] == bytes.fromhex(row["payload"]))
        tol = info["accuracy"]["fit_tolerance"]
        require(0 < tol <= _MAX_SOURCE_MM and info["accuracy"]["closure"] == "fitted")
        require(info["accuracy"]["signed"] == tol)
        require(data.endswith(struct.pack("<d", tol)))
        require(struct.pack("<3d", *info["target_range"], tol) + struct.pack("<2d", *domain) in data)
        return row["byte_offset"], tol

    def pc(self, record):
        return _PCurve(self.frames.packet(record["byte_offset"], 0x20), record)


class _PCurve:
    """An original two-coordinate quintic, checked through all derivative rows."""

    def __init__(self, data, record):
        self.offset = record["byte_offset"]
        self.next = self.offset + len(data)
        self.key = record["id"]
        self.domain = record["range"]
        require(record["degree"] == 5 and not record["extrapolation_sites"])
        require(record["family"] in ("a", "b") and record["tail"] == "0700")
        n = len(record["knots"])
        require(2 <= n <= 63)
        self.knots = np.asarray(record["knots"], dtype=float)
        require(self.knots[0] <= self.domain[0] < self.domain[1] <= self.knots[-1])
        # Arrays are component-major. CATIA can encode negative zero, which
        # may be serialized as positive zero in the intermediate JSON.
        start = len(data) - 56 * n - 21
        require(9 <= start <= 16 and data[start-3:start] == bytes((21, 4*n + 1, 12)))
        self.support_token = data[start-4]
        require(np.array_equal(np.frombuffer(data, "<f8", n, start), self.knots))
        pos = start + n * 8 + 2
        values = []
        for key in ("points", "first_derivatives", "second_derivatives"):
            if key == "second_derivatives":
                pos += 1
            pts = np.frombuffer(data, "<f8", 2 * n, pos).reshape(2, n).T
            require(np.array_equal(pts, record[key]))
            values.append(pts)
            pos += n * 16
        require(data[pos:] == struct.pack("<2d", *self.domain) + b"\x07\x00")
        self.poles = _spans(self.knots, *values)

    def evaluate(self, t):
        return _evaluate(self.knots, self.poles, t)


def _active_domain(src, offset, radius, variable):
    # Immediately following the rolling-ball frame, class 37 owns the
    # ordered class 18 parameter records for the two limits and end arcs.
    data = src.frames.packet(offset, 0x37)
    require(data[0] == 0xB2)
    pos = offset + len(data)
    rows = []
    for i in range(3 if variable else 4):
        row = src.parameters[pos]
        data = src.frames.packet(pos, 0x18)
        require(data[0] == 0xB2 and row["byte_len"] == len(data))
        require(data[5] == 5 + 4 * i and data[6] == row["control"])
        payload = row["payload"]
        vals = [payload["value"]] if payload["kind"] == "scalar" else payload["values"]
        require(1 <= len(vals) <= 3 and np.array_equal(vals, np.frombuffer(data, "<f8", offset=7)))
        rows.append(vals)
        pos += len(data)
    active = rows[0]
    lo, hi = active if len(active) == 2 else [0., *active]
    require(rows[1] == [radius, *active] and rows[-1] == [hi, radius])
    require(variable or rows[2] == ([lo, radius] if lo else [radius]))
    return [lo, hi]


def _cuts(knots, lo, hi):
    # No short span from rounding a parameter that already lies at a knot.
    eps = 64 * np.spacing(hi - lo)
    require(lo < hi and np.min(np.diff(knots)) > 2 * eps)
    return np.r_[lo, knots[(knots > lo + eps) & (knots < hi - eps)], hi]


def _check_tail(packet, data, u, radius, variable):
    require(packet["raw_control"] in (3, 5))
    for key in ("current", "maximal"):
        for axis, expected in (("u", u[[0, -1]]), ("v", [0., radius])):
            require(np.array_equal(np.asarray(packet[f"{key}_{axis}_bits"], "<u8").view("<f8"), expected))
    expected = struct.pack("<5dB2d", u[0], u[-1], 0., radius, radius, packet["raw_control"], 0., radius)
    if variable:
        # This scalar law is auxiliary. The two contact points and centre,
        # verified at each site below, determine each section's actual radius.
        law = packet["scalar_jet"]
        require(law["terminal"] == 0)
        expected += b"\x01\x01"
        for key in ("values_bits", "first_derivative_bits", "second_derivative_bits"):
            values = np.asarray(law[key], "<u8")
            require(values.shape == u.shape and np.isfinite(values.view("<f8")).all())
            expected += values.tobytes()
        expected += bytes(4)
    else:
        expected += b"\x05" + bytes(5)
    require(data == expected + struct.pack("<3d", u[0], u[-1], radius))


class _Contact:
    """Rolling-ball jet with explicit native trimming and optional collapsed tip."""

    def __init__(self, src, definition, packet):
        require(definition["kind"] == "rolling_ball_jet" and definition["degree"] == 5)
        self.offset = packet["frame"]["byte_offset"]
        data = src.frames.packet(self.offset, 0x32)
        require(data[0] == 0xA5 and data[8:] == bytes.fromhex(packet["frame"]["payload"]))
        self.next = self.offset + len(data)
        self.radius, = struct.unpack("<d", struct.pack("<Q", packet["reference_scalar_bits"]))
        require(0 < self.radius < 1e6 and packet["reference_scalar_bits"] == packet["reference_scalar_repeat_bits"])
        scalar = packet["scalar_jet"]["kind"]
        require(scalar in ("absent", "explicit"))
        self.variable = scalar == "explicit"
        stations = definition["stations"]
        n = len(stations)
        require(2 <= n <= 16 and n == packet["site_count"])
        require(data[8:12] == bytes((4*n + 1, 21, 4*n + 1, 12)))
        require(all(row["multiplicity"] == 6 for row in stations))
        self.u = np.array([r["knot"] for r in stations])
        sites = [r["site"] for r in stations]
        self.sites = sites
        values = np.array([[_station(s[k] if k else s) for s in sites]
                           for k in (None, "first_derivative", "second_derivative")], dtype=float)
        raw = np.frombuffer(data, dtype="<f8", offset=12, count=31 * n)
        require(np.array_equal(self.u, raw[:n]) and np.array_equal(values.ravel(), raw[n:]))
        self.spans = _spans(self.u, *values)
        _check_tail(packet, data[12+31*n*8:], self.u, self.radius, self.variable)
        a = values[0, :, :3] - values[0, :, 6:9]
        b = values[0, :, 3:6] - values[0, :, 6:9]
        radii = np.linalg.norm(a, axis=1)
        require(np.all((radii > 0) & (radii < 1e6)))
        self.radius_error = float(np.max(abs(radii - np.linalg.norm(b, axis=1))))
        self.angle_error = float(np.max(abs((a*b).sum(axis=1) / radii**2 - np.cos(values[0, :, 9]))))
        require(max(self.radius_error, self.angle_error) < 1e-9)
        angles = self.spans[:, :, 9]
        require(np.all(angles < math.pi - .01))
        if self.variable:
            require(angles[0, 0] == 0 and np.all(angles.ravel()[1:] > 0) and _distance(a[0], b[0]) < 1e-9)
        else:
            require(np.max(abs(radii - self.radius)) < 1e-9 and np.all(angles > .01))
        for side in (0, 1):
            original = _value(src.curves[f"catia:rolling-ball:limit#{self.offset}:{side}"])
            require(original["kind"] == "nurbs" and original["degree"] == 5 and not original["periodic"])
            require(original["poles"]["kind"] == "polynomial" and original["knots"] == np.repeat(self.u, 6).tolist())
            points = [xyz(p) for p in original["poles"]["points"]]
            require(np.array_equal(points, self.spans[:, :, 3*side:3*side+3].reshape(-1, 3)))
        self.domain = _active_domain(src, self.next, self.radius, self.variable)
        lo, hi = self.domain
        require(self.u[0] <= lo < hi <= self.u[-1])
        if self.variable:
            require(abs(self.u[0] - lo) <= 64 * np.spacing(hi - lo))
        self.knots = _cuts(self.u, lo, hi)
        pair = [r for r in src.pcs.values() if r["range"] == self.domain]
        require(len(pair) == 2 and pair[0]["id"] != pair[1]["id"])
        self.pcs = [src.pc(r) for r in pair]

    def limit(self, side, t):
        return _evaluate(self.u, self.spans[:, :, 3*side:3*side+3], t)

    def arc(self, t, fraction):
        # Spherical interpolation, written with sinc to include the exact
        # coincident, zero-angle cross section without displacing its pole.
        data = _evaluate(self.u, self.spans, t)
        a, b, c = data[..., :3], data[..., 3:6], data[..., 6:9]
        w = data[..., 9] / np.pi
        z = np.asarray(fraction)
        left = (1 - z) * np.sinc((1 - z) * w)
        right = z * np.sinc(z * w)
        return c + ((a-c)*left[..., None] + (b-c)*right[..., None]) / np.sinc(w)[..., None]

    def evaluate(self, uv):
        return self.arc(np.clip(uv[..., 0], *self.domain), uv[..., 1] / self.radius)

    def surface(self):
        return _Jet.surface(self)


def _plane_sense(src, jet, face, corners):
    # On closed, split blends the two halves can have the same four vertices.
    # Compare the jet's tangent normal at its second limit with the oriented
    # adjoining plane. Only original vertices enter the plane area test.
    _, _, a, b = corners
    edge = src.edge_of(face, a, b)
    other = src.other(face, edge)
    plane = src.supports[other]
    if jet.variable:
        require(plane["kind"] == "cylinder")
        return True, None
    require(plane["kind"] == "plane")
    normal, origin = xyz(plane["normal"]), xyz(plane["origin"])
    pts = src.xyz[[u for u, _, _ in src.loop(other)]] - origin
    area = np.cross(pts, np.roll(pts, -1, axis=0)).sum(0) @ normal
    require(abs(area) > 1e-5 and abs(np.linalg.norm(normal) - 1) < 1e-6)
    normal = normal * np.sign(area)
    dots = []
    for site in jet.sites:
        x, y, c = (xyz(site[k]) for k in ("first_limit", "second_limit", "center"))
        require(abs((y - origin) @ normal) < _VERTEX_MM)
        du = xyz(site["first_derivative"]["second_limit"])
        dv = math.cos(site["angle"]) * (y - c) - (x - c)
        n = np.cross(du, dv)
        require(np.linalg.norm(n) > 1e-12)
        dots.append(float((n / np.linalg.norm(n)) @ normal))
    require(np.min(np.abs(dots)) > .999999 and min(dots) * max(dots) > 0)
    start, = [u for u, _, e in src.loop(face) if e == edge]
    return (start == b) == (dots[0] > 0), other


def _bind_contacts(src):
    packets = src.native["consolidated_rolling_ball_continuations"]
    definitions = src.geometry["procedural_surfaces"]
    require(0 < len(packets) == len(definitions) <= _MAX_JETS)
    require(len(_index([p["frame"] for p in packets], "byte_offset")) == len(packets))
    bound, evidence = {}, {}
    for row, packet in zip(definitions, packets):
        jet = _Contact(src, row["definition"], packet)
        ends = np.vstack([jet.limit(k, np.array(jet.domain)) for k in (0, 1)])
        corners, error = src.vertices(ends, _VERTEX_MM)
        require((corners[0] == corners[2]) == jet.variable)
        require(len(set(corners)) == 4 - int(jet.variable))
        candidates = []
        for f in src.unknown:
            if set(corners) == {u for u, _, _ in src.loop(f)}:
                ok, plane = _plane_sense(src, jet, f, corners)
                if ok:
                    candidates.append((f, plane))
        (face, plane), = candidates
        require(face not in bound)
        bound[face] = jet, corners
        evidence[face] = dict(tag=src.faces[face]["tag"], construction=row["id"], offset=jet.offset,
                              frame37=jet.next, u_domain=jet.domain, v_domain=[0., jet.radius],
                              variable=jet.variable, stations=len(jet.u), corners=corners,
                              contact_pcurves=[pc.key for pc in jet.pcs], endpoint_max_mm=error,
                              station_radius_gap_mm=jet.radius_error, station_cos_gap=jet.angle_error,
                              plane_for_orientation=plane)
    return bound, evidence


def _normal_gap(points, support):
    local = points - xyz(support["origin"])
    if support["kind"] == "plane":
        n = xyz(support["normal"])
        require(abs(np.linalg.norm(n)-1) < 1e-6)
        return float(np.max(abs(local @ n)))
    axis = xyz(support["axis"])
    require(abs(np.linalg.norm(axis)-1) < 1e-6)
    rho = np.linalg.norm(np.cross(local, axis), axis=1)
    if support["kind"] == "cylinder":
        return float(np.max(abs(rho - support["radius"])))
    require(support["kind"] == "cone" and support["radius"] == 0. and support["ratio"] == 1.)
    axial = local @ axis
    angle = support["half_angle"]
    require(0 < angle < math.pi / 2 and np.min(axial) > 0)
    return float(np.max(abs(rho * math.cos(angle) - axial * math.sin(angle))))


def _source_cone(src, support, pts, radius):
    """Verify the fitted end section against binary64, not the rounded cone."""
    require(support["kind"] == "cone")
    candidates = []
    for offset in src.frames.offsets(bytes.fromhex("b20329b805")):
        data = src.frames.packet(offset, 0x29)
        q = np.frombuffer(data, "<f8", count=23, offset=5)
        if q[13] <= 0 or not (0 < q[12] < math.pi / 2):
            continue
        half_angle, axis = math.pi / 2 - q[12], q[9:12]
        apex = q[:3] - axis * q[13] / math.tan(half_angle)
        if not np.array_equal(np.float32(apex), xyz(support["origin"])):
            continue
        require(np.isfinite(q).all() and np.float32(half_angle).item() == support["half_angle"])
        require(np.array_equal(np.float32(axis), xyz(support["axis"])))
        require(np.array_equal(np.float32(q[3:6]), xyz(support["ref_direction"])))
        require(_distance(np.cross(q[3:6], q[6:9]), axis) < 1e-12)
        require(np.max(abs(q[3:12].reshape(3, 3) @ q[3:12].reshape(3, 3).T - np.eye(3))) < 1e-12)
        precise = dict(support, origin=_coord(apex), axis=_coord(axis), half_angle=half_angle)
        candidates.append((offset, _normal_gap(pts, precise)))
    (offset, gap), = candidates
    relation, tol = src.relation([0., radius])
    require(gap <= tol and _normal_gap(pts[[0, -1]], support) <= _VERTEX_MM)
    return dict(cone_offset=offset, domain25=relation, fit_tolerance_mm=tol, source_normal_gap_mm=gap)


def _basis5(knots, t):
    knots = np.asarray(knots)
    q = t[:, None]
    require(q.min() >= knots[0] and q.max() <= knots[-1])
    m = ((q >= knots[:-1]) & (q < knots[1:])).astype(float)
    for k in range(1, 6):
        a, b = knots[k:-1]-knots[:-k-1], knots[k+1:]-knots[1:-k]
        m = (m[:, :-1] * (q-knots[:-k-1]) / np.where(a > 0, a, 1)
             + m[:, 1:] * (knots[k+1:]-q) / np.where(b > 0, b, 1))
    m[t == knots[-1], -1] = 1
    require(np.max(abs(m.sum(axis=1)-1)) < 1e-12)
    return m


class _Chart:
    """Biquintic chart followed immediately by three native trim curves."""

    def __init__(self, src, row):
        self.id = row["id"]
        self.offset = int(row["source_object"]["object_id"].split(":")[1])
        self.value = v = _value(row)
        data = src.frames.packet(self.offset, 0x34)
        require(data[0] == 0xA5 and v["kind"] == "nurbs")
        require(v["poles"]["kind"] == "polynomial" and not v["normal_reversed"])
        require(len(v["poles"]["rows"]) == 9 and all(len(line) == 9 for line in v["poles"]["rows"]))
        self.poles = np.asarray([[xyz(p) for p in line] for line in v["poles"]["rows"]])
        require(self.poles.shape == (9, 9, 3))
        raw = np.frombuffer(data, "<f8", offset=63, count=9*9*3)
        require(np.array_equal(raw, self.poles.ravel()))
        require(data[63+raw.nbytes:67+raw.nbytes] == bytes((5, 9, 5, 9)))
        for k, key in enumerate("uv"):
            start = 11 + 27*k
            require(data[start-3:start] == bytes((21, 13, 12)))
            require(v[key+"_degree"] == 5 and not v[key+"_periodic"])
            knots = np.frombuffer(data, "<f8", count=3, offset=start)
            require(np.all(np.diff(knots) > 0))
            require(np.array_equal(np.repeat(knots, [6, 3, 6]), v[key+"_knots"]))
        self.pcs = []
        pos = self.offset + len(data)
        for i in range(3):
            row = src.pcs[pos]
            pc = src.pc(row)
            require(pc.support_token == 4*row["support_id"] + 1)
            if i:
                require(pc.support_token == self.pcs[-1].support_token + 4)
            require(pc.domain == [pc.knots[0], pc.knots[-1]])
            self.pcs.append(pc)
            pos = pc.next
        require(src.frames.take(pos, 3) not in (bytes.fromhex("a50320"), bytes.fromhex("b20320")))

    def evaluate(self, uv):
        return np.einsum("ki,kj,ijc->kc", _basis5(self.value["u_knots"], uv[:, 0]),
                         _basis5(self.value["v_knots"], uv[:, 1]), self.poles)


def _chart_tolerance(src, pc):
    # Class 25 repeats the signed fit tolerance after its parameter map.
    # The source range (binary64, both ends) must select exactly one map.
    matches = []
    key = struct.pack("<2d", *pc.domain)
    for off in src.chart_maps:
        for delta in (41, 42):
            if src.frames.take(off + delta, 16) != key:
                continue
            data = src.frames.packet(off, 0x25)
            lo, hi, tol = struct.unpack_from("<3d", data, delta - 24)
            require(0 < tol < _MAX_SOURCE_MM and lo < hi)
            require(data[delta:delta+16] == key and data.endswith(struct.pack("<d", tol)))
            matches.append((off, tol))
    match, = matches
    return match


class _Ruled:
    """Class 39 stores two corresponding contact jets at V=0 and V=width."""

    def __init__(self, src, offset):
        self.offset = offset
        data = src.frames.packet(offset, 0x39)
        header = src.frames.packet(offset + len(data), 0x38)
        require(header.startswith(bytes.fromhex("b20338480582")))
        # The compact and extended knot labels differ by one byte.
        require(data[9:11] == bytes((21, data[8])))
        require(9 <= data[8] <= 129 and data[8] % 4 == 1)
        n = (data[8] - 1) // 4
        start = len(data) - 48 - n * 19 * 8
        require((start == 12 and data[11] == 12) or (start == 13 and data[11] == 8))
        self.u = np.frombuffer(data, "<f8", n, start)
        jets = np.frombuffer(data, "<f8", 18*n, start + n*8).reshape(3, n, 6)
        self.spans = _spans(self.u, *jets)
        lo, hi, v0, v1, v2, self.width = struct.unpack_from("<6d", data, len(data)-48)
        angle, *axis, s0, s1, t0, t1 = struct.unpack_from("<8d", header, 13)
        require(lo in self.u and hi in self.u and lo < hi and s0 < s1)
        require(v0 == v2 == t0 == 0 and 0 < self.width*2 == v1 == t1)
        self.domain = [lo, hi, v0, v1]
        vec = jets[0, :, :3] - jets[0, :, 3:]
        require(abs(np.linalg.norm(axis)-1) < 1e-12)
        require(np.max(abs(np.linalg.norm(vec, axis=1) - self.width)) < 1e-10)
        require(np.max(abs(vec @ axis - self.width*math.cos(math.radians(angle)))) < 1e-10)

    def evaluate(self, uv):
        a = _evaluate(self.u, self.spans, uv[:, 0])
        return a[:, :3] + uv[:, 1:]/self.width * (a[:, 3:] - a[:, :3])

    def surface(self):
        # Exact piecewise quintic in U, linear in V. The second stored
        # generating curve lies halfway across the complete parameter range.
        poles = np.concatenate([self.spans[0], self.spans[1:, 1:].reshape(-1, 6)])
        a = poles[:, :3]
        b = 2*poles[:, 3:] - a
        return dict(kind="nurbs", u_degree=5, v_degree=1, u_periodic=False,
                    v_periodic=False, normal_reversed=False,
                    u_knots=[float(self.u[0]), *np.repeat(self.u, 5).tolist(), float(self.u[-1])],
                    v_knots=[0., 0., 2*self.width, 2*self.width],
                    poles=dict(kind="polynomial", rows=[[_coord(x), _coord(y)] for x, y in zip(a, b)]))


def _bind_ruled(src, contacts):
    offsets = list(src.frames.offsets(bytes.fromhex("a50339")))
    require(len(offsets) <= _MAX_JETS)
    frames = [_Ruled(src, offset) for offset in offsets]
    bound, evidence = {}, {}
    for f, (jet, corners) in contacts.items():
        edge = src.edge_of(f, *corners[:2])
        face = src.other(f, edge)
        if face not in src.unknown:
            continue
        t = np.linspace(*jet.domain, 2049)
        exact = jet.limit(0, t)
        matches = []
        for pc in jet.pcs:
            uv = pc.evaluate(t)
            for frame in frames:
                lo, hi, bottom, top = frame.domain
                if np.min(uv[:, 1]) < bottom or np.max(uv[:, 1]) > top:
                    continue
                if uv[:, 0].min() < frame.u[0] or uv[:, 0].max() > frame.u[-1]:
                    continue
                if np.max(abs(np.sort(uv[[0, -1], 0]) - [lo, hi])) > 1e-9:
                    continue
                du = np.diff(uv[:, 0])
                if not (np.all(du > 0) or np.all(du < 0)):
                    continue
                relation, tol = src.relation(pc.domain, after=pc.next)
                gap = _distance(frame.evaluate(uv), exact)
                if gap <= tol:
                    matches.append((frame, pc, uv, gap, relation, tol))
        (frame, pc, uv, gap, relation, tol), = matches
        require(face not in bound and face not in contacts)
        bound[face] = frame
        evidence[face] = dict(tag=src.faces[face]["tag"], offset=frame.offset,
                              frame_domain=frame.domain, stations=len(frame.u),
                              shared_edge=edge, adjacent_jet_face=f, pcurve=pc.key,
                              domain25=relation, sampled_gap_mm=gap, fit_tolerance_mm=tol)
        # The two straight rulings must span precisely the B-rep endpoints.
        ends = uv[[0, -1]].copy()
        top, top_gap = src.vertices(frame.evaluate(ends), _VERTEX_MM)
        require(top == corners[:2])
        ends[:, 1] = 0.
        opposite, base_gap = src.vertices(frame.evaluate(ends), _VERTEX_MM)
        evidence[face]["ruling_endpoint_gap_mm"] = max(top_gap, base_gap)
        for a, b in zip(corners[:2], opposite):
            line = src.edge_of(face, a, b)
            require(src.edges[line]["payload"] == "3336")
            require(src.other(face, line) in src.unknown)
    require(len(bound) == len(frames) == len({r.offset for r in bound.values()}))
    return bound, evidence


class _Boundaries:
    """Write directed curves only once, requiring both carriers at shared trims."""

    def __init__(self, src, ruled):
        self.src = src
        self.ruled = ruled
        self.traces = {}
        self.curves = {}
        self.reports = defaultdict(list)
        self.skipped = set()

    def add(self, face, edge, knots, fn, mode, *, tol=_VERTEX_MM, cone_radius=None):
        src = self.src
        record = src.edges[edge]
        lo, hi = map(float, knots[[0, -1]])
        ends = fn(knots[[0, -1]])
        target = src.endpoints(edge)
        forward, reverse = (_distance(a, target) <= tol for a in (ends, ends[::-1]))
        require(forward != reverse)
        if reverse:
            knots = lo + (hi - knots[::-1])
            knots[0], knots[-1] = lo, hi

        def evaluate(t):
            return fn(np.clip(lo + (hi - t) if reverse else t, lo, hi))

        if mode == "chart_lift":
            # Subdivide only the parameter interval. All samples are exact
            # evaluations of the native 2-D pcurve on the native chart.
            knots = np.r_[np.concatenate([np.linspace(x, y, 9)[:-1]
                                           for x, y in zip(knots, knots[1:])]), knots[-1]]
        pts = evaluate(np.linspace(lo, hi, 1025))
        if mode != "chart_lift":
            quantized = np.linalg.norm(np.spacing(np.float32(target)), axis=1) / 2
            require(np.all(np.linalg.norm(pts[[0, -1]] - target, axis=1) <= quantized + 2e-5))
        other = src.other(face, edge)
        adjacent = src.supports[other]
        proof = dict(face=face, role=mode, adjacent=other, reversed=reverse,
                     endpoint_max_mm=_distance(pts[[0, -1]], target))
        if other not in src.unknown:
            gap = _normal_gap(pts, adjacent)
            proof["standard_normal_gap_mm"] = gap
            if cone_radius is not None:
                proof.update(_source_cone(src, adjacent, pts, cone_radius))
            else:
                require(gap <= tol)
                if mode != "chart_lift":
                    require(gap <= np.max(_limits(target, [adjacent])))
        elif mode == "contact_0":
            require(self.ruled[other]["shared_edge"] == edge)
        else:
            require(mode == "end_arc" and cone_radius is None and other not in self.ruled)
        self.reports[edge].append(proof)
        if record["payload"].startswith("3337"):
            require(mode == "end_arc" and other not in src.unknown)
            circle = _value(src.named[record["tag"]])
            require(circle["kind"] == "circle")
            p = pts - xyz(circle["center"])
            axis = xyz(circle["axis"])
            gap = np.hypot(p @ axis, np.linalg.norm(np.cross(p, axis), axis=1) - circle["radius"])
            require(np.max(gap) < _VERTEX_MM)
            proof["original_circle_gap_mm"] = float(np.max(gap))
            self.skipped.add(edge)
            return
        require(not record["payload"] and record["tag"] not in src.named)
        if edge in self.traces:
            require(len(self.reports[edge]) == 2 and mode == self.reports[edge][0]["role"] == "end_arc")
            delta = _distance(pts, self.traces[edge])
            require(delta <= _VERTEX_MM)
            proof["other_jet_gap_mm"] = delta
            return
        curve, fit = _fit_curve(knots, evaluate)
        proof["conversion_gap_mm"] = fit
        self.traces[edge] = pts
        self.curves[edge] = curve, [lo, hi]

    def add_jet(self, face, jet, corners):
        for k in (0, 1):
            e = self.src.edge_of(face, *corners[2*k:2*k+2])
            self.add(face, e, jet.knots, lambda t: jet.limit(k, t), f"contact_{k}")
            a, b = corners[k::2]
            if a != b:
                e = self.src.edge_of(face, a, b)
                self.add(face, e, np.array([0., 1.]), lambda z: jet.arc(jet.domain[k], z), "end_arc",
                         cone_radius=jet.radius if jet.variable else None)

    def add_ruled(self, face, frame):
        lo, hi = frame.domain[:2]
        e, = [e for _, _, e in self.src.loop(face)
              if self.src.supports[self.src.other(face, e)]["kind"] == "plane"]
        self.add(face, e, _cuts(frame.u, lo, hi),
                 lambda t: _evaluate(frame.u, frame.spans[:, :, :3], t), "ruled_base")
        lines = [e for _, _, e in self.src.loop(face) if self.src.edges[e]["payload"] == "3336"]
        require(len(lines) == 2 and all(self.src.other(face, e) in self.ruled for e in lines))
        self.skipped.update(lines)

    def add_chart(self, chart):
        src = self.src
        report = dict(source=chart.id, offset=chart.offset, edges={})
        faces = set()
        for pc in chart.pcs:
            offset, tol = _chart_tolerance(src, pc)

            def lift(t):
                return chart.evaluate(pc.evaluate(t))

            (a, b), gap = src.vertices(lift(np.asarray(pc.domain)), tol)
            (face, edge), = [(f, e) for f in src.unknown for u, v, e in src.loop(f) if {u, v} == {a, b}]
            require(len(src.loop(face)) == 3 and edge not in report["edges"])
            faces.add(face)
            self.add(face, edge, pc.knots, lift, "chart_lift", tol=tol)
            report["edges"][edge] = dict(pcurve=pc.key, pcurve_offset=pc.offset, domain25=offset,
                                         endpoint_max_mm=gap, fit_tolerance_mm=tol)
        face, = faces
        report["tag"] = src.faces[face]["tag"]
        return face, report

    def finish(self):
        require(set(self.curves).isdisjoint(self.skipped))
        require(set(self.curves) | self.skipped == self.src.incident)
        for e in self.curves:
            wanted = set(self.src.edges[e]["faces"]) & (self.src.unknown - set(self.ruled))
            if not wanted:
                wanted = set(self.src.edges[e]["faces"]) & set(self.ruled)
            observed = [proof["face"] for proof in self.reports[e]]
            require(set(observed) == wanted and len(observed) == len(wanted))


def _recover(src):
    contacts, jets = _bind_contacts(src)
    ruled, rules = _bind_ruled(src, contacts)
    edges = _Boundaries(src, rules)
    surfaces, charts = {}, {}
    for f, (jet, corners) in contacts.items():
        surfaces[f], jets[f]["conversion_gap_mm"] = jet.surface()
        edges.add_jet(f, jet, corners)
    for f, frame in ruled.items():
        surfaces[f] = frame.surface()
        edges.add_ruled(f, frame)
    rows = [r for r in src.geometry["surfaces"]
            if r.get("source_object", {}).get("object_id", "").startswith("cgm-a5-surface-frame:")]
    require(len(rows) <= _MAX_JETS)
    for row in rows:
        chart = _Chart(src, row)
        face, proof = edges.add_chart(chart)
        require(face not in surfaces)
        charts[face] = proof
        surfaces[face] = chart.value
    require(set(surfaces) == src.unknown)
    edges.finish()
    return surfaces, edges.curves, dict(jets=jets, ruled=rules, nurbs=charts, edges=dict(edges.reports),
                                       delegated_analytic_edges=sorted(edges.skipped))


def recover_cgr_surfaces(model: dict, graph: dict, arrays: dict) -> tuple[dict, dict, dict]:
    """Recover unsupported native carriers and nonanalytic trims or reject the entire set.

    Face and edge keys refer to the input graph. Edge parameters increase
    from edges[i].vertices[0] toward edges[i].vertices[1]. The caller still
    verifies analytic edges, complete topology, solid and independent mesh.
    """
    try:
        with np.errstate(over="raise", invalid="raise", divide="raise"):
            return _recover(_Source(model, graph, arrays))
    except (IndexError, KeyError, ArithmeticError, TypeError, struct.error) as exc:
        raise ValueError("Invalid CATIA procedural carrier evidence") from exc
