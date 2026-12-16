"""Native V5 offset faces and parameter-bounded curve intersections.

Use only the linked consolidated CGM records for geometry. CGR's separate
binary32 point table is a check on the reader and the identity of its cache.
A split can supersede a cache position only when both active CGM edges
carry the identical interior parameter and the same pair of surfaces.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
import math
import re
import struct

import numpy as np

from . import catia_rolling_ball as rb
from .catia_ball_trims import bind_ball_trims
from .catia_intersections import _fit
from .catia_ruled import _split
from .catia_topology import NativeTopology, axis, frame, require, xyz


def _frame(data, pos, end):
    """Decode short B2..B4 and long A5..A7 records and their tag increments."""
    kind, flags, cls = data[pos:pos + 3]
    short = 0xb2 <= kind <= 0xb4
    require((short or 0xa5 <= kind <= 0xa7) and flags in (3, 19, 131) and cls <= 0x80)
    length_width, delta_width = (1, kind - 0xb2) if short else (4, kind - 0xa5)
    pos += 3
    length = int.from_bytes(data[pos:pos + length_width], "little")
    pos += length_width
    token = data[pos]
    pos += 1
    if delta_width:
        require(token == 4 * delta_width)
        delta = int.from_bytes(data[pos:pos + delta_width], "little")
        pos += delta_width
    else:
        require(token & 3 == 1)
        delta = token >> 2
    require(delta > 0 and 0 < length <= 1_000_000 and pos + length <= end)
    return delta, cls, data[pos:pos + length], pos + length


def _read_records(raw, base, anchors):
    # This consolidated layout declares a 24-bit record count and a byte
    # extent in the directory immediately before the first plane record.
    candidates = []
    for hit in re.finditer(rb"\xb2\x03\x27\x03\x05", raw):
        i = hit.start()
        if i < 23:
            continue
        count = int.from_bytes(raw[i - 23:i - 20], "little")
        end = i + struct.unpack_from("<I", raw, i - 4)[0]
        if (0 < count <= 100_000 and i + count * 5 <= end <= len(raw)
                and base + i <= min(anchors) <= max(anchors) < base + end):
            candidates.append((i, end, count))
    (pos, end, count), = candidates
    records, tag = {}, 0
    for _ in range(count):
        start = pos
        delta, cls, payload, pos = _frame(raw, pos, end)
        tag += delta
        records[tag] = (base + start, cls, payload)
    require(pos == end and tag < 2**32)
    return records


def _ref(tag, data, pos):
    """A compact relative tag, or a little-endian distance with a width prefix."""
    token = data[pos]
    pos += 1
    n = token >> 2
    if not token & 1:
        require(0 < n <= 4 and pos + n <= len(data))
        n, pos = int.from_bytes(data[pos:pos + n], "little"), pos + n
    return (tag + n + 1 if token & 2 else tag - n), pos


def _source(item, name):
    source = item["source_object"]
    require(source["format"] == "catia" and source["instance_path"] == [])
    prefix, value = source["object_id"].split(":")
    require(prefix == "cgm-" + name and 0 < len(value) <= 10)
    return int(value, 10 if name == "a5-surface-frame" else 16)


def _segments(native):
    require(len(native["finjpl_segments"]) <= 128)
    size = 0
    for segment in native["finjpl_segments"]:
        size += segment["byte_len"]
        require(len(segment["data"]) == 2 * segment["byte_len"] and size <= 32 * 1024**2)
        yield segment["byte_offset"], bytes.fromhex(segment["data"])


def _cache(raw, tags):
    """Index a compact CATCGRCont point block by its ordered CGM vertex tags."""
    count = len(tags)
    require(1 < count < 255 and b"CATCGRCont" in raw)
    marker = b"\x01\x06" + bytes([count]) + b"\x05\x08\x01"
    require(raw.count(marker) == 1)
    start = raw.index(marker) + 3
    rows = {}
    for tag in tags:
        token = b"\x54" + struct.pack("<I", tag) + b"\x00\x00"
        require(raw.count(token) == 1)
        rows[raw.index(token)] = tag
    keys = sorted(rows)
    require(keys[0] >= start + 15 * count and np.all(np.diff(keys) == 7))
    positions = {}
    for i, offset in enumerate(keys):
        pos = start + 15 * i
        require(raw[pos:pos + 3] == b"\x05\x08\x01")
        positions[rows[offset]] = np.array(struct.unpack_from("<3f", raw, pos + 3))
    return positions


class _CGM:
    def __init__(self, native, anchors):
        self.native = native
        parts = list(_segments(native))
        (base, raw), = [(base, buf) for base, buf in parts
                       if base <= min(anchors) and max(anchors) < base + len(buf)]
        self.records = _read_records(raw, base, anchors)
        (self.cgr_offset, self.cgr), = [(base, buf) for base, buf in parts if b"CATCGRCont" in buf
                                        and "SceneGraph".encode("utf-16le") in buf]
        self.pcurves = {r["byte_offset"]: r for r in native["consolidated_pcurves"]}
        self.owners = {r["frame"]["byte_offset"]: r for r in native["consolidated_owner_packets"]}
        require(len(self.pcurves) == len(native["consolidated_pcurves"])
                and len(self.owners) == len(native["consolidated_owner_packets"]))

    def cls(self, tag):
        return self.records[tag][1]

    def offset(self, tag):
        return self.records[tag][0]

    def data(self, tag, cls):
        require(self.cls(tag) == cls)
        return self.records[tag][2]

    def refs(self, tag, count, skip=0):
        data, pos = self.records[tag][2], skip
        result = []
        for _ in range(count):
            target, pos = _ref(tag, data, pos)
            require(target in self.records)
            result.append(target)
        return result, data[pos:]

    def first(self, tag):
        return self.refs(tag, 1)[0][0]

    def counted(self, tag, cls):
        data = self.data(tag, cls)
        require(0x81 <= data[0] <= 0x90)
        return self.refs(tag, data[0] - 0x80, 1)

    def pcurve(self, tag):
        require(self.cls(tag) == 0x20)
        record = self.pcurves[self.offset(tag)]
        require(record["degree"] == 5 and record["family"] in ("a", "b")
                and record["extrapolation_sites"] == 0 and record["tail"] == "0700")
        knots = np.asarray(record["knots"], dtype="<f8")
        require(2 <= len(knots) <= 64 and record["range"] == [knots[0], knots[-1]])
        fields = [np.asarray(record[k], dtype="<f8") for k in ("points", "first_derivatives", "second_derivatives")]
        require(all(x.shape == (len(knots), 2) for x in fields))
        # The native packet stores the U and V vectors consecutively.
        body = self.refs(tag, 1)[1]
        start = 3 + knots.nbytes
        count = 4 * len(knots) + 1
        require(count <= 255 and body[:3] == bytes((21, count, 12)) and body[3:start] == knots.tobytes()
                and body[start:start + 2] == bytes((count, 1)))
        start += 2
        for i, field in enumerate(fields):
            start += int(i == 2)
            require(np.array_equal(np.frombuffer(body, dtype="<f8", count=field.size, offset=start), field.T.ravel()))
            start += field.nbytes
        require(body[start:] == struct.pack("<2d", *record["range"]) + b"\x07\x00")
        return knots, rb._spans(knots, *fields)


def _verify_graph(cgm, topo, geo, affected):
    """Check the CGM edge, endpoint and incidence links independent of CADIR."""
    points = {p["id"]: _source(p, "vertex") for p in geo["points"]}
    vert = {v["id"]: points[v["point"]] for v in geo["vertices"]}
    require(len(set(vert.values())) == len(vert) == len(points) == len(topo.vertices))
    cache = _cache(cgm.cgr, set(vert.values()))
    cgm.vertices = vert
    cgm.incident, cgm.active = {}, defaultdict(set)
    for key, tag in vert.items():
        require(cgm.data(tag, 0x5d)[-1] == 0)
        owner = cgm.first(tag)
        refs, tail = cgm.counted(owner, 5)
        require(not tail and len(set(refs)) == len(refs) and all(cgm.cls(z) == 6 for z in refs))
        cgm.incident[tag] = set(refs)
        require(np.linalg.norm(topo.vertices[key] - cache[tag]) < 5.e-6)
    cgm.cache = cache
    cgm.face_keys = {}
    for item in topo.faces.values():
        surface = item["surface"]
        tag = _source(topo.surfaces[surface], "carrier")
        require(surface not in cgm.face_keys and cgm.data(tag, 0x5f)[0] >= 0x82)
        cgm.face_keys[surface] = (tag, *cgm.refs(tag, 2, 1)[0])
    require(len({s[0] for s in cgm.face_keys.values()}) == len(cgm.face_keys))
    definitions = {p["curve"]: p["definition"] for p in geo["procedural_curves"]}
    require(len(definitions) == len(geo["procedural_curves"]))
    cgm.edges, cgm.uses = {}, defaultdict(list)
    checked, linked = set(), set()
    for key, edge in topo.edges.items():
        curve = edge["carrier"]["curve"]
        tag = _source(topo.curves[curve], "edge-support")
        require(tag not in checked and cgm.cls(tag) == 0x5e)
        checked.add(tag)
        (domain, a, b, left, right), tail = cgm.refs(tag, 5)
        require(len(tail) == 1 and cgm.cls(domain) in (0x23, 0x24, 0x25))
        expected = [vert[edge["ends"][k]] for k in ("start", "end")]
        require(expected == [a, b] or (tail == b"\x2a" and expected == [b, a]))
        for vertex, mark in ((a, left), (b, right)):
            require(mark in cgm.incident[vertex] and cgm.counted(mark, 6)[0][0] == domain)
            cgm.active[vertex].add(mark)
        cgm.edges[key] = (domain, a, b, left, right)
        cgm.uses[domain].append(key)
        ids = [face["surface"] for face, _ in topo.sides[key]]
        if curve in definitions:
            spec = definitions[curve]
            ctx = spec["context"]
            require(spec["kind"] == "intersection" and ctx["parameter_range"] == edge["carrier"]["param_range"])
            require(Counter(s["surface"] for s in ctx["sides"]) == Counter(ids))
            linked.add(curve)
        if key not in affected:
            continue
        witnesses, _ = cgm.counted(domain, cgm.cls(domain))
        require(len(witnesses) == 2)
        supports = []
        for ref in witnesses:
            if cgm.cls(ref) == 0x24:
                (ref,), _ = cgm.counted(ref, 0x24)
            require(cgm.cls(ref) in (0x18, 0x20))
            supports.append(cgm.first(ref))
        require(Counter(supports) == Counter(cgm.face_keys[s][1] for s in ids))
    require(linked == definitions.keys() and cgm.active.keys() == cgm.incident.keys())


def _spline(value, payload=None):
    from OCP.Geom import Geom_BSplineSurface
    from OCP.TColgp import TColgp_Array2OfPnt
    from OCP.TColStd import TColStd_Array1OfInteger, TColStd_Array1OfReal
    from OCP.gp import gp_Pnt

    require(value["kind"] == "nurbs" and value["poles"]["kind"] == "polynomial"
            and not any(value[k] for k in ("normal_reversed", "u_periodic", "v_periodic")))
    rows = value["poles"]["rows"]
    require(2 <= len(rows) <= 256 and all(2 <= len(row) == len(rows[0]) <= 256 for row in rows))
    net = np.array([[xyz(p) for p in row] for row in rows], dtype="<f8")
    require(np.max(np.abs(net)) <= 1.e6)
    params, degrees, pos = [], [], 0
    for i, name in enumerate("uv"):
        degree, knots = value[name + "_degree"], np.asarray(value[name + "_knots"], dtype="<f8")
        require(degree in (1, 5, 10) and knots.shape == (net.shape[i] + degree + 1,) and np.isfinite(knots).all())
        grid, mult = np.unique(knots, return_counts=True)
        require(np.all(np.diff(knots) >= 0) and mult[0] == mult[-1] == degree + 1
                and np.all(mult[1:-1] <= degree) and np.all(np.diff(grid) > 1.e-12))
        if payload is not None:
            # Two supported A5 encodings, one span or a C2 quintic sequence.
            if len(grid) == 2:
                marker = bytes((4 * degree + 1, 9, 12))
                require(degree in (1, 5))
            else:
                require(degree == 5 and len(grid) < 64 and np.all(mult[1:-1] == 3))
                marker = bytes((21, 4 * len(grid) + 1, 8, 9))
            raw = marker + grid.tobytes()
            require(payload.startswith(raw, pos))
            pos += len(raw)
        a, b = TColStd_Array1OfReal(1, len(grid)), TColStd_Array1OfInteger(1, len(grid))
        for j, (x, m) in enumerate(zip(grid, mult), 1):
            a.SetValue(j, float(x))
            b.SetValue(j, int(m))
        params.extend((a, b))
        degrees.append(degree)
    if payload is not None:
        require(payload.startswith(b"\x01" + net.tobytes(), pos))
    poles = TColgp_Array2OfPnt(1, len(rows), 1, len(rows[0]))
    for i, row in enumerate(net, 1):
        for j, p in enumerate(row, 1):
            poles.SetValue(i, j, gp_Pnt(*p))
    u, um, v, vm = params
    return Geom_BSplineSurface(poles, u, v, um, vm, *degrees)


def _fit_offset(surface, bounds, basis):
    """Tensor interpolation, split on source knots, checked on a separate grid."""
    spans = []
    for i, name in enumerate("uv"):
        a, b = bounds["lower"][i], bounds["upper"][i]
        knots = basis[name + "_knots"]
        require(knots[0] - 1.e-9 <= a < b <= knots[-1] + 1.e-9 and b - a > 1.e-6)
        spans.append(np.unique([a, *[x for x in knots if a + 1.e-6 < x < b - 1.e-6], b]))
    inverse = np.linalg.inv(rb._basis(rb._SAMPLES, 10))
    checks = np.linspace(0., 1., 31)
    weights = rb._basis(checks, 10)
    strips, error = [], 0.
    for i, (a, b) in enumerate(zip(spans[0], spans[0][1:])):
        row = []
        for j, (c, d) in enumerate(zip(spans[1], spans[1][1:])):
            def sample(t):
                return np.array([[surface.Value(x, y).Coord() for y in c + (d - c) * t]
                                 for x in a + (b - a) * t])

            block = np.einsum("ij,jkd,lk->ild", inverse, sample(rb._SAMPLES), inverse)
            if i:
                block[0] = strips[-1][-1, j * 10:j * 10 + 11]
            if j:
                block[:, 0] = row[-1][:, -1]
            values = np.einsum("ij,jkd,lk->ild", weights, block, weights)
            gap = rb._distance(values, sample(checks))
            require(gap <= 2.e-7)
            error = max(error, gap)
            row.append(block[:, 1:] if j else block)
        strips.append(np.concatenate(row, axis=1)[1 if i else 0:])
    net = np.concatenate(strips)
    return {"kind": "nurbs", "u_degree": 10, "v_degree": 10,
            "u_knots": rb._knot_vector(spans[0]), "v_knots": rb._knot_vector(spans[1]),
            "poles": {"kind": "polynomial", "rows": [[rb._coord(q) for q in row] for row in net]},
            "normal_reversed": False, "u_periodic": False, "v_periodic": False}, error


def _bind(cgm, topo, geo, bases, slots):
    from OCP.Geom import Geom_OffsetSurface

    surfaces, originals, offsets, errors = {}, {}, {}, []
    for sid, (face, chart, owner) in cgm.face_keys.items():
        output = topo.surfaces[sid]["geometry"]
        if output["value"]["kind"] != "unknown":
            continue
        direct = cgm.cls(chart) == 0x2e
        require(chart not in surfaces and (direct or cgm.cls(chart) == 0x30))
        target = cgm.first(chart)
        base = target if direct else cgm.first(target)
        original = bases[cgm.offset(base)]
        value = original["geometry"]["value"]
        geometry = _spline(value, cgm.data(base, 0x34))
        packet = cgm.owners[cgm.offset(owner)]
        require(bytes.fromhex(packet["frame"]["payload"]) == cgm.data(owner, 0x62))
        require(packet["face_node"]["frame"]["byte_offset"] == cgm.offset(face))
        bounds = packet["payload"]["numeric_bounds"]
        require(struct.pack("<4d", *bounds["lower"], *bounds["upper"]) in cgm.data(owner, 0x62))
        if direct:
            require(base not in originals and cgm.refs(chart, 1)[1] == b"")
            originals[base] = sid
            output["value"] = value
        else:
            require(cgm.cls(target) == 0x31 and base not in offsets)
            distance, u, v, x, y = struct.unpack("<5d", cgm.refs(target, 1)[1])
            require(0 < abs(distance) < 1.e4 and u < x and v < y)
            require(cgm.data(chart, 0x30) == b"\x05" + cgm.data(target, 0x31)[:-32]
                    + b"\x01" + struct.pack("<4d", u, x, v, y))
            geometry = Geom_OffsetSurface(geometry, distance)
            mapped, error = _fit_offset(geometry, bounds, value)
            errors.append(error)
            offsets[base] = (sid, distance, [u, v, x, y], target)
            output["value"] = mapped
        surfaces[chart] = geometry
    require(originals.keys() == offsets.keys() and len(offsets) == len(slots) == len(bases))
    # The reader can emit the same unbound offset description twice and
    # omit its neighbour. Verify every hint against an actual 31 record.
    # Only the 5F -> 30 -> 31 -> 34 chain determines the active support.
    hints = {bases[cgm.offset(k)]["id"]: (k, value) for k, value in offsets.items()}
    unbound = set(hints)
    pending, assigned = [], {}
    for row in slots:
        hint = row["definition"]
        k, (_, d, limits, _) = hints[hint["support"]]
        require((hint["distance"], row["record_bounds"]) == (d, limits))
        require(topo.surfaces[row["surface"]]["geometry"]["value"]["kind"] == "unknown")
        require(row["surface"] not in unbound and row["surface"] not in cgm.face_keys)
        unbound.add(row["surface"])
        if k in assigned:
            pending.append(row)
        else:
            assigned[k] = row
    for k, row in zip(sorted(offsets.keys() - assigned.keys()), pending, strict=True):
        assigned[k] = row
    links = []
    for k, row in assigned.items():
        sid, d, bounds, target = offsets[k]
        require(row["definition"]["distance"] == d)
        row["surface"], row["record_bounds"] = sid, bounds
        row["definition"]["support"] = originals[k]
        links.append({"surface": sid, "support": originals[k], "offset_record": target, "support_record": k})
    unknowns = cgm.native["unknowns"]
    require(Counter(s for r in unknowns for s in r["links"] if s in unbound) == Counter(unbound))
    for record in unknowns:
        record["links"] = [s for s in record["links"] if s not in unbound]
    require(topo.surfaces.keys() - unbound == cgm.face_keys.keys())
    geo["surfaces"] = [s for s in geo["surfaces"] if s["id"] not in unbound]
    return surfaces, links, max(errors)


def _pieces(cgm, topo, key):
    domain, a, b, start, end = cgm.edges[key]
    (plane, other), _ = cgm.counted(domain, 0x23)
    knots, controls = cgm.pcurve(plane)
    require(knots.shape == (2,) and knots[0] == 0. and np.array_equal(cgm.pcurve(other)[0], knots))
    payload = cgm.data(cgm.first(plane), 0x27)
    require(payload[:2] == b"\xe4\xd9" and len(payload) == 50)
    y, z = struct.unpack_from("<2d", payload, 2)
    points = np.stack([controls[0, :, 1], y + controls[0, :, 0], np.full(6, z)], axis=1)
    edge = topo.edges[key]
    value = topo.curve(edge)
    require(value["kind"] == "nurbs" and value["degree"] == 5 and not value["periodic"]
            and value["poles"]["kind"] == "polynomial" and value["knots"] == np.repeat(knots, 6).tolist()
            and edge["carrier"]["param_range"] == knots.tolist())
    poles = np.array([xyz(q) for q in value["poles"]["points"]])
    reverse, = [r for r in (False, True) if np.array_equal(points[::-1] if r else points, poles)]
    require(cgm.vertices[edge["ends"]["start"]] == a and cgm.vertices[edge["ends"]["end"]] == b)
    left, right = (end, start) if reverse else (start, end)
    (owners, marker), (bind, cut) = cgm.counted(left, 6), cgm.counted(right, 6)
    require(cut[0] == 0x80)
    t = struct.unpack_from("<d", cut, 1)[0]
    require(0 < t < knots[1])
    retained, rest = _split(points, t / knots[1])
    if reverse:
        retained, rest = retained[::-1], rest[::-1]
    if len(bind) == 2:
        require(not reverse and owners == [domain, other] and bind == [domain, plane])
        require(marker == b"\x88" and cut == struct.pack("<BdB", 0x80, t, 5))
        require(cgm.uses[domain] == [key] and cgm.cls(cgm.first(other)) == 0x2b)
        return t, retained, None
    expected = [domain, plane, other]
    require(bind == owners == expected and marker == b"\x8a" and cgm.cls(cgm.first(other)) == 0x37)
    require(cut == struct.pack("<BdBdB", 0x80, t, 5, t, 5))
    peer, = [item for item in cgm.uses[domain] if item != key]
    partner = topo.edges[peer]
    require(topo.curve(partner)["kind"] == "unknown" and partner["carrier"]["param_range"] == [0., 1.])
    _, x, y, first, last = cgm.edges[peer]
    require(cgm.vertices[partner["ends"]["start"]] == x and cgm.vertices[partner["ends"]["end"]] == y)
    shared, inner, outer = (a, last, first) if reverse else (b, first, last)
    require({a, b} & {x, y} == {shared} and shared == (y if reverse else x))
    require(cgm.counted(inner, 6) == (expected, cut) and cgm.counted(outer, 6) == (expected, b"\x85"))
    require(cgm.active[shared] == {inner, right})
    dormant, = cgm.incident[shared] - cgm.active[shared]
    (old, companion), old_mark = cgm.counted(dormant, 6)
    require(old_mark == b"\x88" and old not in cgm.uses and old < domain)
    require(companion in cgm.counted(old, 0x23)[0])
    vertex = edge["ends"]["start" if reverse else "end"]
    point = retained[0 if reverse else -1]
    require(np.array_equal(topo.vertices[vertex], cgm.cache[shared]))
    require(np.linalg.norm(point - cgm.cache[shared]) < 5.e-4)
    return t, retained, (peer, rest, vertex, shared, point, dormant)


def _history(cgm, topo, updates, cuts):
    """Tie each old cache coordinate to the inactive torus boundary.

    The old torus UV and the end of a now trimmed curve coincide. Its
    original endpoint rounds to the CGR point and its *active* end is the
    opposite end of the new continuation. Neither endpoint is inferred
    from the cache.
    """
    consumed = set()
    for update in updates.values():
        dormant = update["inactive_parameter"]
        (history, witness), _ = cgm.counted(dormant, 6)
        torus = cgm.first(witness)
        require(cgm.cls(torus) == 0x2b)
        old_uv = cgm.pcurve(witness)[1][0, 0]
        target = update["continuation_endpoint_record"]
        candidates = []
        for key in cuts:
            domain, _, end, _, _ = cgm.edges[key]
            (_, secondary), _ = cgm.counted(domain, 0x23)
            if end == target and cgm.first(secondary) == torus:
                candidates.append((key, secondary))
        (key, secondary), = candidates
        require(key not in consumed)
        consumed.add(key)
        delta = float(np.linalg.norm(old_uv - cgm.pcurve(secondary)[1][-1, -1]))
        require(delta < 1.e-10)
        end_point = xyz(topo.curve(topo.edges[key])["poles"]["points"][-1])
        require(np.array_equal(end_point.astype("<f4"), cgm.cache[update["vertex_record"]]))
        update.update({"historical_intersection": history, "common_torus_record": torus,
                       "torus_uv_gap": delta, "cached_untrimmed_endpoint_of": key})


def _verify_rolling_pairs(cgm, topo, jets):
    """Each paired UV solution must use the two operands of this very edge.

    The last 06 parameter in this layout stores a span number and a
    displacement within the span, rather than an absolute knot value.
    Both markers must prove that the entire fitted interval is active.
    """
    mapped = set(jets["mapped_edges"]) - set(jets["transverse_arcs"])
    require(mapped and mapped == jets["paired_by_edge"].keys())
    ids = [r["id"] for r in cgm.pcurves.values()]
    require(len(ids) == len(set(ids)))
    used = set()
    for key in sorted(mapped):
        domain, _, _, first, last = cgm.edges[key]
        (a, b), body = cgm.counted(domain, 0x23)
        require(body[:3] == b"\x0a\x85\x0d" and cgm.uses[domain] == [key])
        charts = {cgm.face_keys[f["surface"]][1]: topo.surface(f)["kind"] for f, _ in topo.sides[key]}
        require(set(charts.values()) == {"cylinder", "torus"})
        selected = {}
        for tag in (a, b):
            parent = cgm.first(tag)
            record = cgm.pcurves[cgm.offset(tag)]
            require(record["support_id"] == tag - parent and record["id"] not in used)
            used.add(record["id"])
            selected[charts[parent]] = record["id"]
        require(jets["paired_by_edge"][key] == [selected["cylinder"], selected["torus"]])
        knots, _ = cgm.pcurve(a)
        require(np.array_equal(knots, cgm.pcurve(b)[0]) and knots[0] == 0.)
        hi = knots[-1]
        tolerance = struct.unpack_from("<d", body, 3 + 16)[0]
        require(0 < tolerance <= rb._EDGE_MM)
        require(body[3:] == struct.pack("<9d", 0., hi, tolerance, 0., hi, 1., 0., hi, tolerance))
        owners = [domain, domain, a, b]
        require(cgm.counted(first, 6) == (owners, struct.pack("<BdBB", 0x82, 0., 5, 1)))
        marker = struct.pack("<BdBB", 0x81, hi - knots[-2], 4 * (len(knots) - 1) + 1, 2)
        require(cgm.counted(last, 6) == (owners, marker))
    require(Counter(jets["paired_native_trims"]) == Counter(used))


def _trim(cgm, topo, geo, errors):
    pts = {p["id"]: p for p in geo["points"]}
    vertices = {v["id"]: pts[v["point"]] for v in geo["vertices"]}
    cuts, updates, replacements = {}, {}, {}
    for key in sorted(errors):
        edge = topo.edges[key]
        t, poles, split = _pieces(cgm, topo, key)
        full = np.array([xyz(p) for p in topo.curve(edge)["poles"]["points"]])
        gap = rb._distance(full[[0, -1]], topo.endpoints(edge))
        require(1.e-3 < gap < 1. and key not in replacements)
        cuts[key] = {"parameter": t, "carrier": cgm.edges[key][0], "reader_endpoint_gap_mm": gap}
        replacements[key] = poles
        if split:
            peer, rest, vertex, tag, point, dormant = split
            require(peer not in replacements and vertex not in updates)
            opposite, = set(cgm.edges[peer][1:3]) - {tag}
            replacements[peer] = rest
            updates[vertex] = {"vertex_record": tag, "active_parameters": sorted(cgm.active[tag]),
                               "continuation_endpoint_record": opposite,
                               "inactive_parameter": dormant, "cgr_position_mm": cgm.cache[tag].tolist(),
                               "cgm_position_mm": point.tolist(),
                               "cache_gap_mm": float(np.linalg.norm(point - cgm.cache[tag]))}
    require(cuts and updates)
    _history(cgm, topo, updates, cuts)
    for key, update in updates.items():
        vertices[key]["position"] = rb._coord(np.array(update["cgm_position_mm"]))
        topo.vertices[key] = xyz(vertices[key]["position"])
    for key, poles in replacements.items():
        edge = topo.edges[key]
        require(rb._distance(poles[[0, -1]], topo.endpoints(edge)) < 1.e-6)
        a, b = edge["carrier"]["param_range"]
        value = topo.curve(edge)
        value.clear()
        value.update({"kind": "nurbs", "degree": 5, "periodic": False, "knots": [a] * 6 + [b] * 6,
                      "poles": {"kind": "polynomial", "points": [rb._coord(q) for q in poles]}})
    return cuts, updates, set(replacements)


def _prepare(model, report):
    geo, native = model["geometry"], model["native"]["catia"]
    counts = report["check_report"]["entity_counts"]
    slots = [p for p in geo["procedural_surfaces"] if p["definition"]["kind"] == "offset"]
    require(0 < len(slots) <= 32 and 0 < len(geo["edges"]) <= 2048)
    bases = {_source(s, "a5-surface-frame"): s for s in geo["surfaces"]
             if s.get("source_object", {}).get("object_id", "").startswith("cgm-a5-surface-frame:")}
    require(len(bases) == len(slots) and len(geo["surfaces"]) == counts["surfaces"])
    original = {x["id"] for x in geo["surfaces"] if x["geometry"]["value"].get("kind") == "unknown"}
    original &= {face["surface"] for face in geo["faces"]}
    missing = {x["id"] for x in geo["curves"] if x["geometry"]["value"]["kind"] == "unknown"}
    require(len(original) == counts["surfaces_unknown_geometry"])
    require(len(geo["procedural_surfaces"]) == counts["procedural_surfaces"]
            and len(geo["procedural_curves"]) == counts["procedural_curves"])
    jets = bind_ball_trims(model)
    adjusted = dict(counts, surfaces=counts["surfaces"] - jets["rebound_procedural_surfaces"])
    unknown = frozenset(s["id"] for s in geo["surfaces"] if s["geometry"]["value"]["kind"] == "unknown")
    topo = NativeTopology(model, adjusted, allowed_unknown_surfaces=unknown)
    findings = [f for f in report["check_report"]["findings"] if f["severity"] == "error"]
    errors = {f["entity"] for f in findings}
    require(len(errors) == len(findings) > 0)
    affected = {key for key, edge in topo.edges.items() if edge["carrier"]["curve"] in missing
                or any(face["surface"] in original for face, _ in topo.sides[key])} | errors
    cgm = _CGM(native, bases.keys())
    _verify_graph(cgm, topo, geo, affected)
    _verify_rolling_pairs(cgm, topo, jets)
    surfaces, links, errors_fit = _bind(cgm, topo, geo, bases, slots)
    cuts, updates, replacements = _trim(cgm, topo, geo, errors)
    for finding in findings:
        gap = cuts[finding["entity"]]["reader_endpoint_gap_mm"]
        require(finding["rule"] == "geometry_consistency.edge-curve-endpoints-miss-edge-vertex"
                and finding["message"] == f"edge curve endpoints miss the edge's vertex positions by {gap:.6f}")
    require(len(original) == len(surfaces) + len(jets["mapped_faces"]))
    return topo, cgm, surfaces, affected, missing, replacements, {
        "method": "linked_cgm_offset_charts_and_parameter_trims",
        "resolved_surfaces": len(original), "rebound_procedural_surfaces": counts["surfaces"] - len(geo["surfaces"]),
        "verified_trim_errors": sorted(cuts), "native_trims": cuts, "cgr_cache_differences": updates,
        "cgr_segment_offset": cgm.cgr_offset, "cgr_point_source": "CATCGRCont SceneGraph binary32",
        "split_parameter_source": "CGM 5E edge and 5D vertex via 05 incidence and matching 06 parameters",
        "offset_bindings": links, "rolling_ball": jets,
        "offset_fit_max_error_mm": errors_fit, "geometry_equivalence_verified": False,
    }


def _triple(marker):
    value = struct.unpack_from("<d", marker, 1)[0]
    require(math.isfinite(value) and marker == struct.pack("<BdBdBd", 0x80, value, 5, value, 0, value))
    return value


def _iso(body):
    code = body[0]
    if code == 0x16:
        hi, = struct.unpack("<d", body[1:])
        return 1, 0., 0., hi
    if code == 6:
        constant, hi = struct.unpack("<2d", body[1:])
        return 1, constant, 0., hi
    require(code in (1, 2))
    constant, low, high = struct.unpack("<3d", body[1:])
    return 0, constant, low, high


def _trace(geom, constant_index, constant, lo, hi):
    require(np.isfinite([constant, lo, hi]).all() and lo < hi)

    def evaluate(t):
        u = lo + t * (hi - lo)
        return np.array([(geom.Value(constant, x) if constant_index == 0 else geom.Value(x, constant)).Coord()
                         for x in u])

    return evaluate


def _accuracy(cgm, domain):
    record, = [r for r in cgm.native["consolidated_domain_relations"]
               if r["byte_offset"] == cgm.offset(domain)]
    data = record["data"]
    payload = cgm.data(domain, 0x25)
    fit = data["accuracy"]["fit_tolerance"]
    require(0 < fit <= 2.e-4 and data["accuracy"]["signed"] == fit)
    require(payload == bytes.fromhex(record["payload"]) and payload.endswith(struct.pack("<d", fit)))
    require(struct.pack("<3d", *data["target_range"], fit) in payload)
    return data


def _interval_equal(first, second):
    require(np.max(abs(np.asarray(first) - np.asarray(second))) < 1.e-10)


def _traces(cgm, surfaces, key):
    """Build traces from the directed CGM interval and its two named operands."""
    domain, _, _, left, right = cgm.edges[key]
    cls = cgm.cls(domain)
    (a, b), _ = cgm.counted(domain, cls)
    (refs, start), (other, end) = cgm.counted(left, 6), cgm.counted(right, 6)
    require(refs == other)
    if cls == 0x24:
        require(cgm.cls(a) == cgm.cls(b) == 0x18)
        candidates = []
        for tag in (a, b):
            sid = cgm.first(tag)
            i, const, lo, hi = _iso(cgm.refs(tag, 1)[1])
            require(i == 1)
            if refs == [domain, a]:
                require(start == b"\x88" and end == b"\x84")
            else:
                require(refs == [domain, domain, a, b])
                lo = _triple(start)
                hi = hi if end == b"\x85\x02" else _triple(end)
            candidates.append(_trace(surfaces[sid], i, const, lo, hi))
        return candidates
    data = _accuracy(cgm, domain)
    target, source = data["target_range"], data["source"]["range"]
    if cgm.cls(a) == 0x24:
        # A nested 24 interval references the chart. The companion explicitly
        # stores the full polynomial in the negative-Y plane basis (-X,Z).
        require(refs == [domain, a] and start == b"\x88" and end == b"\x84")
        (nested,), payload = cgm.counted(a, 0x24)
        require(cgm.first(nested) in surfaces and cgm.cls(nested) == 0x18)
        require(payload[:2] == b"\x0f\x84")
        _interval_equal(struct.unpack("<2d", payload[2:]), target)
        origin = cgm.data(cgm.first(b), 0x27)
        require(origin[:3] == b"\x08\xe5\x1b")
        ordinate, normal = struct.unpack("<2d", origin[3:])
        require(normal == -1.)
        knots, poles = cgm.pcurve(b)
        _interval_equal(knots[[0, -1]], source)

        def plane(t):
            uv = rb._evaluate(knots, poles, knots[0] + t * (knots[-1] - knots[0]))
            return np.stack([-uv[:, 0], np.full(len(t), ordinate), uv[:, 1]], axis=1)

        return [plane]
    first, second = cgm.first(a), cgm.first(b)
    if first in surfaces:
        require(second not in surfaces and refs == [domain, a, b] and start == b"\x8a")
        _interval_equal(_iso(cgm.refs(b, 1)[1])[2:], source)
        if cgm.cls(a) == 0x20:
            require(end == b"\x85")
            knots, poles = cgm.pcurve(a)
            _interval_equal(knots[[0, -1]], target)

            def chart(t):
                uv = rb._evaluate(knots, poles, knots[0] + t * (knots[-1] - knots[0]))
                return np.array([surfaces[first].Value(u, v).Coord() for u, v in uv])

            return [chart]
        require(cgm.cls(a) == cgm.cls(b) == 0x18)
        i, const, lo, hi = _iso(cgm.refs(a, 1)[1])
        _interval_equal((lo, hi), target)
        if end[0] == 0x80:
            _interval_equal(struct.unpack("<2d", end[1:]), (hi, source[1]))
        else:
            require(end[0] == 0x81)
            _interval_equal(struct.unpack("<d", end[1:]), (source[1],))
        return [_trace(surfaces[first], i, const, lo, hi)]
    require(second in surfaces and refs == [domain, domain, a, b] and cgm.cls(b) == 0x18)
    knots, _ = cgm.pcurve(a)
    _interval_equal(knots[[0, -1]], target)
    require(start == struct.pack("<BdBB", 0x82, target[0], 5, 1)
            and end == struct.pack("<BdBB", 0x81, target[1], 5, 2))
    i, const, lo, hi = _iso(cgm.refs(b, 1)[1])
    _interval_equal((lo, hi), source)
    return [_trace(surfaces[second], i, const, lo, hi)]


def _complete(cgm, topo, surfaces):
    errors, paired = {}, {}
    checks = np.linspace(0., 1., 257)
    for key, edge in topo.edges.items():
        value = topo.curve(edge)
        if value["kind"] != "unknown":
            continue
        domain, a, b, _, _ = cgm.edges[key]
        require(cgm.uses[domain] == [key] and edge["carrier"]["param_range"] == [0., 1.])
        require([a, b] == [cgm.vertices[edge["ends"][k]] for k in ("start", "end")])
        oriented = []
        for trace in _traces(cgm, surfaces, key):
            target = topo.endpoints(edge)
            endpoints = trace(np.array([0., 1.]))
            flip, = [reverse for reverse in (False, True)
                     if rb._distance(endpoints[::-1] if reverse else endpoints, target) <= 1.e-3]
            oriented.append((lambda t, f=trace: f(1. - t)) if flip else trace)
        if len(oriented) == 2:
            paired[key] = rb._distance(oriented[0](checks), oriented[1](checks))
            require(paired[key] < 2.e-7)
        fitted, errors[key] = _fit(oriented[0], edge["carrier"]["param_range"])
        value.clear()
        value.update(fitted)
    require(errors and paired)
    return errors, paired


def _samples(value, interval):
    """Evaluate the active trim of a retained or generated carrier."""
    t = np.linspace(*interval, 41)
    require(np.isfinite(t).all() and t[0] < t[-1])
    if value["kind"] == "line":
        return xyz(value["origin"]) + t[:, None] * axis(value["direction"])
    if value["kind"] == "circle":
        points = np.stack([np.cos(t), np.sin(t), np.zeros(len(t))], axis=1)
        require(value["radius"] > 0)
        return xyz(value["center"]) + value["radius"] * (points @ frame(value).T)
    require(value["kind"] == "nurbs" and value["poles"]["kind"] == "polynomial" and not value["periodic"])
    knots, degree = np.array(value["knots"]), value["degree"]
    require(degree in (5, 10) and degree * 2 < len(knots) <= 2048 and np.all(np.diff(knots) >= 0)
            and knots[degree] <= t[0] < t[-1] <= knots[-degree - 1])
    active = knots[(knots > t[0]) & (knots < t[-1])]
    cuts = np.unique(np.r_[t[0], active, t[-1]])
    t = np.unique(np.r_[t, cuts, (cuts[1:] + cuts[:-1]) * .5])[:, None]
    weights = ((t >= knots[:-1]) & (t < knots[1:])).astype(float)
    for d in range(1, degree + 1):
        left = knots[d:-1] - knots[:-d-1]
        right = knots[d+1:] - knots[1:-d]
        weights = ((t - knots[:-d-1]) / np.where(left == 0, 1, left) * weights[:, :-1]
                   + (knots[d+1:] - t) / np.where(right == 0, 1, right) * weights[:, 1:])
    if t[-1, 0] == knots[-1]:
        weights[-1, -1] = 1.
    require(np.max(abs(weights.sum(axis=1) - 1.)) < 1.e-10)
    return weights @ np.asarray([xyz(p) for p in value["poles"]["points"]])


def _distance(points, value, surface):
    if value["kind"] == "plane":
        return abs((points - xyz(value["origin"])) @ axis(value["normal"]))
    if value["kind"] == "cylinder":
        coords = (points - xyz(value["origin"])) @ frame(value)
        return abs(np.linalg.norm(coords[:, :2], axis=1) - value["radius"])
    if value["kind"] == "torus":
        coords = (points - xyz(value["center"])) @ frame(value)
        radial = np.linalg.norm(coords[:, :2], axis=1) - value["major_radius"]
        return abs(np.hypot(radial, coords[:, 2]) - value["minor_radius"])
    from OCP.GeomAPI import GeomAPI_ProjectPointOnSurf
    from OCP.gp import gp_Pnt

    require(value["kind"] == "nurbs" and surface is not None)
    results = []
    for p in points:
        hit = GeomAPI_ProjectPointOnSurf(gp_Pnt(*p), surface)
        require(hit.NbPoints() > 0)
        results.append(hit.LowerDistance())
    return np.asarray(results)


def _validate(cgm, topo, affected, fitted):
    charts, residuals, discrepancies = {}, {}, {}
    pinned, extra = set(), set()
    for key in sorted(affected):
        edge = topo.edges[key]
        points = _samples(topo.curve(edge), edge["carrier"]["param_range"])
        endpoints = topo.endpoints(edge)
        gaps = np.linalg.norm(points[[0, -1]] - endpoints, axis=1)
        domain, a, b, left, right = cgm.edges[key]
        for i, name in enumerate(("start", "end")):
            v = cgm.vertices[edge["ends"][name]]
            if gaps[i] < 1.e-5:
                pinned.add(v)
                continue
            # This vertex must also be fixed by another incident carrier
            # and by the original point packet. Keep both the vertex and
            # the CGM locus untouched and report the observed gap.
            require(key in fitted and v == (a, b)[i] and np.array_equal(cgm.cache[v], endpoints[i]))
            require((left, right)[i] in cgm.incident[v] and len(cgm.active[v]) >= 3)
            if cgm.cls(domain) == 0x24:
                require(gaps[i] < 1.e-4 and len(cgm.counted((left, right)[i], 6)[0]) == 4)
            else:
                operands, _ = cgm.counted(domain, 0x25)
                require(all(cgm.cls(k) == 0x18 and cgm.refs(k, 1)[1][0] == 1 for k in operands))
                require(gaps[i] < 1.e-3)
            extra.add(v)
            discrepancies.setdefault(key, {})[name] = float(gaps[i])
        distances = []
        for face, _ in topo.sides[key]:
            sid, value = face["surface"], topo.surface(face)
            if value["kind"] == "nurbs" and sid not in charts:
                charts[sid] = _spline(value)
            distances.append(_distance(points, value, charts.get(sid)))
        residuals[key] = float(np.max(distances))
        require(residuals[key] < 2.e-4)
        if residuals[key] > 1.e-5:
            fit = _accuracy(cgm, domain)["accuracy"]["fit_tolerance"]
            require(np.max(np.asarray(distances)[:, 1:-1]) < fit + 5.e-6)
            # A finite offset chart can end before a retained analytic line
            # at a fitted corner. Both support operands have their own fit.
            if topo.curve(edge)["kind"] == "line" and key not in fitted:
                require(residuals[key] < 2 * fit + 5.e-6)
            else:
                require(residuals[key] < fit + 5.e-6)
    require(extra <= pinned)
    return residuals, discrepancies


def _recover(model, report):
    topo, cgm, surfaces, affected, missing, replacements, result = _prepare(model, report)
    fits, pairs = _complete(cgm, topo, surfaces)
    built = set(fits) | replacements | set(result["rolling_ball"]["mapped_edges"])
    require(missing == {topo.edges[k]["carrier"]["curve"] for k in built - set(result["verified_trim_errors"])})
    counts = dict(report["check_report"]["entity_counts"])
    counts["surfaces"] -= result["rebound_procedural_surfaces"]
    final = NativeTopology(model, counts)
    require(all(final.curve(edge)["kind"] != "unknown" for edge in final.edges.values()))
    residuals, discrepancies = _validate(cgm, final, affected, fits)
    cache_gap = max(item["cache_gap_mm"] for item in result["cgr_cache_differences"].values())
    endpoint_gap = max((gap for sides in discrepancies.values() for gap in sides.values()), default=0.)
    result.update({
        "resolved_curves": len(missing), "linked_cgm_edges": len(cgm.edges), "verified_boundary_edges": len(affected),
        "paired_isoparametric_traces": len(pairs), "paired_trace_max_gap_mm": max(pairs.values()),
        "curve_fit_max_error_mm": max(fits.values()), "sampled_support_max_residual_mm": max(residuals.values()),
        "native_curve_endpoint_gaps_mm": discrepancies,
        "native_curve_endpoints_snapped": False, "fit_is_sampled": True, "approximate": True,
        "trim_warning": (f"按 CGM 的有效裁剪参数确定分界点，和显示缓存最大相差 {cache_gap:.6g} 毫米。"
                         f"已保留原生曲线端点，记录的最大端点偏差为 {endpoint_gap:.6g} 毫米。请独立复核。"),
        "warning": "The active CGM trims supersede the listed display-cache points. "
                   "Native curve endpoint gaps are retained without snapping. Compare independently for review.",
    })
    return result


def recover_offsets(model: dict, report: dict) -> dict | None:
    """Apply only a fully verified recovery. Failure leaves the input intact."""
    try:
        trial = deepcopy(model)
        evidence = _recover(trial, report)
    except (KeyError, IndexError, TypeError, AttributeError, ValueError, RuntimeError, ArithmeticError,
            struct.error, np.linalg.LinAlgError, RecursionError):
        return None
    model.update(trial)
    return evidence
