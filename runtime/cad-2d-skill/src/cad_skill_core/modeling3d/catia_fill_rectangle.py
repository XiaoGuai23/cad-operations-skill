"""Recover one independently evidenced rectangular CATIA Fill for separate review.

The sketch, directed CGM trim cycle and sheet bounds must agree. Native storage
of a sheet does not establish the feature's visibility or suppression state.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import re
import struct

import numpy as np

from .catia_fill_cgm import _cgm_segment, _frame_run, _references
from .catia_topology import require


def _uint(data, offset):
    return struct.unpack_from("<I", data, offset)[0]


def _slice(raw, row, header):
    start, size = row["byte_offset"], row["byte_len"]
    require(0 <= start and 12 <= size <= 65536 and start + size <= len(raw))
    data = raw[start:start+size]
    require(data.startswith(header) and _uint(data, 2) == size)
    return data


class _Sketch:
    """Resolve the Fill's boundary and only children of that sketch's own graph."""

    def __init__(self, native, raw):
        self.raw = raw
        entities = native["entity_records"]
        fill, = [e for e in entities if (e.get("compact_class") or {}).get("name") == "GSMFill"]
        graph = fill["object_graph"]
        rows = [e for e in entities if e["object_graph"] == graph]
        self.entities = {e["entity_id"]: e for e in rows}
        require(len(self.entities) == len(rows) <= 50000)
        objects = [o for o in native["object_graph_records"] if o["parent"] == graph]
        self.objects = {o["entity_id"]: o for o in objects}
        require(len(self.objects) == len(objects) == len(rows))
        # Entity IDs are stored on the definition side. The graph rows are
        # linked by ordinal, not by physically adjacent feature identifiers.
        for group in (rows, objects):
            group.sort(key=lambda row: row["byte_offset"])
            require(all(i == row["ordinal"] for i, row in enumerate(group)))
            require(all(a["byte_offset"] + a["byte_len"] == b["byte_offset"] for a, b in zip(group, group[1:])))
        entries = native["catalog_entries"]
        key, = [r["parent"] for r in entries if r["id"] == fill["compact_class"]["entry"]]
        record, = [r for r in native["object_graphs"] if r["id"] == graph]
        require(record["catalog"] == key)
        catalog = [r for r in entries if r["parent"] == key]
        self.catalog = {r["ordinal"]: r for r in catalog}
        require(len(self.catalog) == len(catalog))
        self.fill_id = fill["entity_id"]
        header, fields, _ = self.read(self.fill_id, "GSMFill")
        require(fields.startswith(b"\x32") and fields[5:8] == bytes.fromhex("828180"))
        self.label(_uint(fields, 1)-1, "Boundary")
        self.sketch_id = _uint(fields, 8)
        parent, body, _ = self.read(self.sketch_id, "PRTSketch")
        require(parent[3:] == header[3:] and parent[3] == 0x80)
        self.label(body[0]-52, "_FtrList")
        count = body[1] - 0x81
        require(0 < count <= 125 and body[2+count*6] == 0x81)
        self.children = {}
        for k in range(2, 2+count*6, 6):
            require(body[k:k+2] == bytes.fromhex("8180"))
            child = _uint(body, k+2)
            require(child not in self.children)
            self.children[child] = self.entities[child]["compact_class"]["name"]

    def label(self, ordinal, name):
        row = self.catalog[ordinal]
        start = row["byte_offset"]
        key = name.encode("ascii")
        require(row["value"] == name and start >= 0)
        require(self.raw[start:start+1+len(key)] == bytes([len(key)+1]) + key)
        return row["id"]

    def read(self, key, name):
        entity, obj = self.entities[key], self.objects[key]
        require(obj["entity_record"] == entity["id"] and entity["object_record"] == obj["id"])
        require(obj["ordinal"] == entity["ordinal"])
        info = entity["compact_class"]
        require(info["name"] == name and info["entry"] == self.label(info["ordinal"], name))
        data = _slice(self.raw, entity, b"|\x05")
        n = entity["definition_len"]
        require(data[7:9] == b"|\x06" and _uint(data, 9) == n and data[7+n:9+n] == b"|\x07")
        prefix = bytes.fromhex(entity["definition_prefix"])
        require(data[13:7+n] == prefix + b"\xea" + struct.pack("<I", key) + bytes.fromhex(entity["definition_suffix"]))
        token = info["ordinal"] + 52
        if token < 256:
            require(prefix[2] == token)
        else:
            require(prefix[2] == 0x32 and _uint(prefix, 3) == info["ordinal"] + 1)
        size = entity["value_len"]
        require(_uint(data, 9+n) == size and 6 <= size and len(data)-n-size in (13, 25))
        values = data[13+n:7+n+size]
        require(values == bytes.fromhex(entity["value_payload"]))
        require(data[7+n+size:] == bytes.fromhex(entity["record_suffix"]))
        record = _slice(self.raw, obj, b"|\x09")
        require(record[8] == data[6+n])
        j = record.index(b"|\x0a", 6)
        require(_uint(record, j+2) == len(record)-j and record[-1] == 0xfe)
        return record[6:j], record[j+6:], values

    def child(self, key, name):
        require(self.children[key] == name)
        parent, body, values = self.read(key, name)
        require(parent[3:8] == b"\x80" + struct.pack("<I", self.sketch_id))
        return body, values

    def check(self, height, corners):
        support, = [k for k, kind in self.children.items() if kind == "SketchSupport"]
        _, values = self.child(support, "SketchSupport")
        # Unit basis X,Z and origin (0, height, 0). Each scalar is encoded
        # as zero, plus/minus one, or an explicit little-endian binary64.
        origin = _coordinates(values, bytes.fromhex("e8e007378a81"), 9)
        require(origin == [1., 0., 0., 0., 0., 1., 0., height, 0.])
        pairs = {}
        flags, = [i for i, e in self.catalog.items() if e["value"] == "MngFlgs"]
        self.label(flags, "MngFlgs")
        auxiliary = b"\x32" + struct.pack("<I", flags+1) + bytes.fromhex("82e8e00a37828101fe")
        for key, kind in self.children.items():
            if kind != "2DLine":
                continue
            body, values = self.child(key, kind)
            require(len(body) == 13 and body[1] == body[7] == 0x80)
            self.label(body[0]-52, "StartPoint")
            self.label(body[6]-52, "EndPoint")
            ids = [_uint(body, j) for j in (2, 8)]
            pts = [_coordinates(self.child(p, "2DPoint")[1], bytes.fromhex("e8e407378381"), 2) for p in ids]
            x, v, dx, dv, low, high, scale = _coordinates(values, bytes.fromhex("e8e407378881"), 7)
            require(low < high and scale == 1. and abs(dx*dx + dv*dv - 1.) < 1e-12)
            _same(pts, [[x + t*dx, v + t*dv] for t in (low, high)])
            if auxiliary in values:
                continue
            side, = [i for i, edge in enumerate(([0, 1], [3, 2])) if np.max(abs(pts - corners[edge])) < 1e-9]
            require(side not in pairs)
            pairs[side] = dict(line=key, endpoints=ids)
        require(set(pairs) == {0, 1} and len({p for pair in pairs.values() for p in pair["endpoints"]}) == 4)
        return dict(fill=self.fill_id, sketch=self.sketch_id, support=support, lines=list(pairs.values()),
                    fill_record=self.objects[self.fill_id]["byte_offset"])


def _coordinates(values, signature, count):
    require(values.count(signature) == 1)
    pos = values.index(signature) + len(signature)
    result = []
    for _ in range(count):
        code = values[pos]
        pos += 1
        if code == 0xe6:
            result.append(struct.unpack_from("<d", values, pos)[0])
            pos += 8
        else:
            require(code in (0xe7, 0xe8, 0xe9))
            result.append(float(0xe8 - code))
    require(values[pos] == 0xfe and np.isfinite(result).all())
    return result


def _same(values, expected):
    require(np.max(np.abs(np.asarray(values) - np.asarray(expected))) <= 1e-9)


def _sheet(raw):
    # Plane normal to Y, three parameter lines and one two-pole degree-one
    # boundary. Only the explicit delta-tagged single-loop form is supported.
    match, = re.finditer(rb"\xb2\x03\x27(?:\x2a.\xb4\xed.{40}|\x0b.\x08\xed\x1b.{8})"
                         rb"(?=\xb2\x03\x18\x2a)", raw, re.S)
    f = _frame_run(raw, match.start(), 33)
    layout = [0x27, 0x18, 0x18, 0x18, 0x21, 0x61, 0x5f, 0x62]
    require([r.kind for r in f] == layout + [0x5d, 5, 0x5e, 0x24, 6, 6] * 4 + [0x5b])
    require(all(r.flag == 3 for r in f[:-1]) and f[-1].flag == 0x13)
    require(all(r.token == (9 if j in (5, 32) else 5) for j, r in enumerate(f) if j))
    plane = f[0].payload
    y, = struct.unpack_from("<d", plane, 2 if len(plane) == 42 else 3)
    poles = f[4].payload
    require(poles[:2] == b"\x11\x1e" and poles[10:13] == b"\x05\x09\x0c")
    width, = struct.unpack_from("<d", poles, 2)
    low, high, x0, z1, x1, top = struct.unpack("<6d", poles[13:])
    values = [struct.unpack("<5d" if i == 0 else "<3d", r.payload[2:]) for i, r in enumerate(f[1:4])]
    z0 = values[1][2]
    require(x1 - x0 > 1e-6 and z1 - z0 > 1e-6 and max(map(abs, (x0, x1, y, z0, z1))) < 1e7)
    _same([high-low, width, top], [width, x1-x0, z1])
    corners = np.array([[x0, z1], [x0, z0], [x1, z0], [x1, z1]])
    if len(plane) == 42:
        _same(struct.unpack("<4d", plane[10:]), [x0, x1, z0, z1])
    # Each pcurve names this plane, with explicit unit direction or an
    # encoded positive U/V axis. Confirm BOTH ends of each symmetric interval.
    for i, (prefix, params) in enumerate(zip((0x08, 0x88, 0x48), values)):
        require(f[i+1].payload[:2] == bytes([5 + 4*i, prefix]) and params[0] < 0)
        direction = (params[3:], (1., 0.), (0., 1.))[i]
        if i == 0:
            _same(direction, (0., -1.))
        end = np.asarray(direction) * params[0]
        _same([params[1:3] + end, params[1:3] - end], corners[i:i+2])
    _cycle(f)
    box = f[-1].payload
    require(box[:4] == bytes.fromhex("81710501") and _references(f[-1]) == (f[5].index,))
    require((len(box) == 31 and box[28] == 8) or box[28:] == b"\x03")
    # Single-precision modeler bounds include an outward 0.1 mm margin.
    require(box[4:28] == struct.pack("<6f", x0-.1, x1+.1, y-.1, y+.1, z0-.1, z1+.1))
    return f, y, corners


def _cycle(f):
    require(_references(f[5]) == (f[6].index,) and f[5].payload[2:] == bytes.fromhex("001303"))
    require(_references(f[6]) == (f[0].index, f[7].index) and f[6].payload[3:] == b"\x05")
    uses = [j for i in range(4) for j in (f[i+1].index, f[10+6*i].index)]
    require(_references(f[7]) == (*uses, f[0].index) and f[7].payload[10:] == bytes.fromhex("8441df0601"))
    ends = []
    for i in range(4):
        pos = 8 + 6*i
        vertex, incidence, edge, trim, first, last = f[pos:pos+6]
        curve = f[i+1]
        require(vertex.payload == b"\x03\x00" and len(incidence.payload) == 3)
        require(_references(trim) == (curve.index,))
        span = b"\x0f\x87" if i < 3 else b"\x0f\x84" + curve.payload[13:29]
        require(trim.payload[2:] == span)
        for k, param in enumerate((first, last)):
            require(_references(param) == (trim.index, curve.index))
            val = (b"\x88", b"\x84")[k] if i < 3 else b"\x80" + (bytes(8), curve.payload[2:10])[k] + b"\x05"
            require(param.payload[3:] == val)
        # The two parameter-use references on a class 5e edge are stored
        # in endpoint order, independent of the adjacent records' allocation.
        order = (first.index, last.index) if i == 0 else (last.index, first.index)
        ids = _references(replace(edge, payload=b"\x85" + edge.payload))
        require(len(edge.payload) == 6 and edge.payload[-1] == (0x21 if i == 0 else 0x22))
        require(ids == (trim.index, vertex.index, f[8+6*((i+1) % 4)].index, *order))
        ends.append(order)
    for i, incidence in enumerate(f[9:32:6]):
        require(set(_references(incidence)) == {ends[i-1][1], ends[i][0]})


def _foreign_target(segment, start, offset, vertex_no, limit):
    """Resolve a spurious external scanner link only by its exact local CGM tag."""
    row, = _frame_run(segment, offset-start, 1)
    require(row.kind == 0x5e and len(row.payload) == 6 and vertex_no in (0, 1))
    ref = row.payload[1+vertex_no]
    require(ref & 3 == 3)
    target = row.index + 1 + (ref >> 2)
    while row.index < target:
        require(row.offset + 5 + len(row.payload) < limit and segment[row.offset] == 0xb2)
        next_row, = _frame_run(segment, row.offset+5+len(row.payload), 1)
        row = replace(next_row, index=next_row.index + row.index)
    require(row.index == target and row.kind == 0x5d and row.payload == b"\x07\x00")
    require(segment[row.offset] == 0xb2 and row.offset + 5 + len(row.payload) <= limit)
    return start + row.offset


def _cross_check(native, segment, start, f):
    """Cross-check raw offsets against the CADIR carrier and ownership tables."""
    def records(name):
        return native["consolidated_" + name]

    offsets = [start + r.offset for r in f]

    def find(name, j):
        row, = [r for r in records(name) if r.get("frame", r)["byte_offset"] == offsets[j]]
        return row

    def check_frame(r, j):
        require(r["byte_offset"] == offsets[j] and r["flag"] == f[j].flag and r["header_token"] == f[j].token)
        require(bytes.fromhex(r["payload"]) == f[j].payload)

    if len(f[0].payload) == 42:
        plane = find("plane_carriers", 0)
        require(plane["selector"] == 0xed and plane["payload"]["kind"] == "scalar_lane")
        require(plane["payload"]["values"] == list(struct.unpack("<5d", f[0].payload[2:])))
    else:
        require(all(r["byte_offset"] != offsets[0] for r in records("plane_carriers")))
    for j in (1, 2, 3):
        row = find("parameter_points", j)
        require(row["control"] == f[j].payload[1] and row["operand"] == dict(encoding="inline", value=j))
        require(row["payload"]["kind"] == ("five_scalars" if j == 1 else "three_scalars"))
        require(row["payload"]["values"] == list(struct.unpack("<5d" if j == 1 else "<3d", f[j].payload[2:])))
    roster, owner, bounds = find("class61_records", 5), find("owner_packets", 7), find("class5b5c_records", 32)
    check_frame(roster["frame"], 5)
    require(roster["members"] == [dict(encoding="owned_child", orientation_bit=True, value=0)])
    require(roster["roster_control"] == 3 and roster["zero_prefix"] is True)
    require(owner["face_node"]["target_encoding"] == "compact" and owner["face_node"]["terminal"] == "0305")
    require(owner["payload"]["tail"] == f[7].payload[10:].hex())
    check_frame(owner["face_node"]["frame"], 6)
    check_frame(owner["frame"], 7)
    check_frame(bounds, 32)
    require(bounds["class"] == 0x5b and owner["face_node"]["target"] == f[6].index-f[0].index)
    tokens = f[7].payload[1:10]
    require(owner["payload"]["references"] == [token >> 2 for token in tokens])
    encodings = ["owned_child" if token & 2 else "backward_distance" for token in tokens]
    require(owner["payload"]["reference_encodings"] == encodings and owner["payload"]["kind"] == "counted")
    edges = records("edge_nodes")
    nodes = sorted((r for r in edges if r.get("allocation_owner") == owner["id"]), key=lambda r: r["byte_offset"])
    vertices = offsets[8:32:6]
    require([r["byte_offset"] for r in nodes] == offsets[10:32:6])
    identities = [v for v in records("vertex_identities") if v.get("endpoint_record") in vertices]
    require(len(identities) == len({v["id"] for v in identities}) == 4)
    corrections = []
    for i, edge in enumerate(nodes):
        a, b = vertices[i], vertices[(i+1) % 4]
        require(edge["allocation_ordinal"] == 2 + 6*i and edge["endpoint_records"] == [a, b])
        require(edge["parameter_selectors"] == ([1, 2] if i == 0 else [2, 1]))
        require(edge["tail"] == f[10+6*i].payload[-1])
        vertex, = [v for v in identities if v["endpoint_record"] == a]
        incident = [e for e in edges if a in e.get("endpoint_records", [])]
        require(sorted(vertex["incident_edge_nodes"]) == sorted(e["id"] for e in incident))
        if len(incident) == 2:
            require(vertex["allocation_owner"] == owner["id"])
        else:
            require(len(incident) > 2 and vertex.get("allocation_owner") is None)
        for other in incident:
            n, = [k for k, point in enumerate(other["endpoint_records"]) if point == a]
            require(other["vertices"][n] == vertex["id"])
            if other.get("allocation_owner") != owner["id"]:
                require(len(corrections) < 4)
                pos = other["byte_offset"]
                actual = _foreign_target(segment, start, pos, n, f[0].offset)
                corrections.append(dict(edge_offset=pos, scanner_vertex=a, native_vertex=actual))
    return dict(plane_offset=offsets[0], sheet_offset=offsets[5], owner=owner["id"],
                edge_offsets=offsets[10:32:6], bounds_offset=offsets[32], foreign_link_corrections=corrections)


def extract_planar_rectangles(model: dict, part: Path) -> list[dict]:
    """Return a proven independent native review sheet, or fail on ambiguity."""
    try:
        require(0 < part.stat().st_size <= 128 << 20)
        native, segment, start = _cgm_segment(model, part)
        raw = part.read_bytes()
        require(raw[start:start+len(segment)] == segment)
        sketch = _Sketch(native, raw)
        source = sketch.objects[sketch.fill_id]["id"]
        feature, = [f for f in model["design"]["features"] if f.get("native_ref") == source]
        require(isinstance(feature["id"], str) and feature["id"])
        operation = feature["definition"]["operation"]
        bounds = operation["value"]["bounds"]
        require(operation["kind"] == "patch" and bounds["kind"] == "loops" and not bounds["inner"])
        require(len(bounds["outer"]) == 1 and bounds["outer"][0]["curve"]["picks"]["kind"] == "unread")
        frames, height, corners = _sheet(segment)
        evidence = dict(method="native_sketch_cgm_rectangle", visibility="unknown", suppression="unknown",
                        sketch=sketch.check(height, corners), cgm=_cross_check(native, segment, start, frames))
        points = [(float(u), height, float(v)) for u, v in corners]
        return [dict(native_id=feature["id"], points=points, normal=(0., -1., 0.),
                     u_axis=(1., 0., 0.), evidence=evidence)]
    except (OSError, KeyError, IndexError, TypeError, ValueError, AttributeError, OverflowError, struct.error) as exc:
        raise ValueError("Unproven native rectangular CATIA Fill") from exc
