"""Read native planar sketch boundaries without making or fitting STEP geometry.

Only the wide-catalog, two-boundary GSMFill layout is supported. The PRTSketch
member list and reverse references must agree. Resolve edges by identity before
testing coordinates, so proximity never creates or joins a boundary.
"""

from __future__ import annotations

import math
import struct

from .catia_topology import require as _require

_EPS = 1e-6
_SHEET = "catia:outer-sheet:"
_LINE = bytes.fromhex("e8e407378881")
_POINT = bytes.fromhex("e8e407378381")
_SUPPORT = bytes.fromhex("e8e007378a81")


def _name(row):
    return row.get("compact_class", {}).get("name")


def has_sketch_boundary(model: dict) -> bool:
    """Route a sketch declaration to strict validation even if its edges are missing."""
    native = model["native"]["catia"]
    entities = native["entity_records"]
    sketches = {(z["object_graph"], z["entity_id"] + 1) for z in entities if _name(z) == "PRTSketch"}
    fills = {(z["object_graph"], z["object_record"]) for z in entities if _name(z) == "GSMFill"}
    for obj in native["object_graph_records"]:
        if (obj["parent"], obj["id"]) in fills:
            fields = obj["payload"]["fields"]
            if len(fields) >= 3 and isinstance(fields[2], dict):
                ref = fields[2].get("Reference", {})
                if ref.get("offset") == 6 and (obj["parent"], ref.get("value")) in sketches:
                    return True
    return False


def _numbers(row, marker, count):
    raw = bytes.fromhex(row["value_payload"])
    _require(raw.count(marker) == 1)
    i = raw.index(marker) + len(marker)
    values = []
    for _ in range(count):
        tag = raw[i]
        i += 1
        if tag == 0xE6:
            value, = struct.unpack_from("<d", raw, i)
            i += 8
        else:
            _require(marker == _SUPPORT and tag in (0xE7, 0xE8, 0xE9))
            value = float(0xE8 - tag)
        _require(math.isfinite(value))
        values.append(value)
    _require(raw[i:].startswith(b"\xe7\xfe" if marker == _LINE else b"\xfe"))
    return tuple(values)


def _index(rows, key):
    result = {row[key]: row for row in rows}
    _require(len(rows) == len(result))
    return result


def _atom(n):
    # Compact, positive one- and two-byte integers in object records.
    _require(type(n) is int and 1 <= n <= 3840)
    if n <= 80:
        return bytes([0x80 + n])
    return bytes([0xD1 + ((n - 1) >> 8), (n - 1) & 255])


def _wide(n):
    return b"\x32" + struct.pack("<I", n)


def _frame(tag, size):
    return struct.pack("<BBI", 0x7C, tag, size)


class _Graph:
    """Bind CADIR's decoded records to the same native segment and catalog."""

    def __init__(self, native, fill):
        self.id = fill["object_graph"]
        graph, = [x for x in native["object_graphs"] if x["id"] == self.id]
        segment, = [s for s in native["finjpl_segments"] if s["id"] == graph["finjpl_segment"]]
        self.data = bytes.fromhex(segment["data"])
        self.base = segment["byte_offset"]
        _require(len(self.data) == segment["byte_len"])
        self.catalog = graph["catalog"]
        self.start = graph["byte_offset"]
        self.stop = self.start + graph["byte_len"]
        self.entries = _index([z for z in native["catalog_entries"] if z["parent"] == self.catalog], "ordinal")
        self.entities = _index([z for z in native["entity_records"] if z["object_graph"] == self.id], "entity_id")
        self.objects = _index([z for z in native["object_graph_records"] if z["parent"] == self.id], "entity_id")
        _require(self.entities.keys() == self.objects.keys())
        for records in (self.entries, self.entities, self.objects):
            _require(len({z["id"] for z in records.values()}) == len(records))

    def symbol(self, name):
        entry, = [e for e in self.entries.values() if e["value"] == name]
        pos = entry["byte_offset"] - self.base
        expected = bytes([len(name) + 1]) + name.encode("ascii")
        _require(pos >= 0 and self.data[pos:pos + len(expected)] == expected)
        return entry["ordinal"] + 1

    def selector(self, item, name):
        ref = self.symbol(name)
        _require(item["name"] == name and item["ordinal"] == ref - 1 and
                 item["entry"] == self.entries[ref - 1]["id"])
        return ref

    def record(self, eid):
        row, obj = self.entities[eid], self.objects[eid]
        _require(obj["id"] == row["object_record"] and obj["entity_record"] == row["id"] and
                 obj["ordinal"] == row["ordinal"] and self.start <= obj["byte_offset"] <= self.stop - obj["byte_len"])
        cls = row["compact_class"]
        ref = self.selector(cls, cls["name"])
        _require(cls["token"] == {"Wide": ref})
        # The definition embeds both the class selector and the physical entity id.
        p = row["byte_offset"] - self.base
        raw = self.data[p:p + row["byte_len"]]
        length = row["definition_len"]
        data = bytes.fromhex(row["value_payload"])
        _require(p >= 0 and len(raw) == row["byte_len"] and raw[:6] == _frame(5, len(raw)))
        _require(raw[7:13] == _frame(6, length) and raw[15:20] == _wide(ref))
        _require(raw[25:30] == b"\xea" + struct.pack("<I", eid))
        _require(row["value_len"] == 6 + len(data) and
                 raw[7 + length:] == _frame(7, 6 + len(data)) + data + bytes.fromhex(row["record_suffix"]))
        p = obj["byte_offset"] - self.base
        raw = self.data[p:p + obj["byte_len"]]
        head = obj["head"]
        _require(head[:2] == [{"Lead": obj["lead"]}, "Separator"] and obj["class_ref"] == head[3]["Reference"])
        prefix = bytes([obj["lead"], 1]) + b"".join(_atom(h["Reference"]) for h in head[2:])
        header = _frame(9, obj["byte_len"]) + prefix + _frame(10, obj["payload"]["size"] + 6)
        _require(p >= 0 and raw.startswith(header) and len(raw) == len(header) + obj["payload"]["size"])
        return obj["payload"]["fields"], raw[len(header):]

    def boundary(self, fill):
        fields, raw = self.record(fill["entity_id"])
        ref = self.symbol("Boundary")
        selections = fill["definition_schema_selections"]
        _require([s["offset"] for s in selections] == [2, 7] and
                 all(self.selector(s, "Boundary") == ref for s in selections))
        pos = fill["byte_offset"] - self.base
        _require(self.data[pos + 20:pos + 25] == _wide(ref - 1))
        sketch_ref = fields[2]["Reference"]["value"]
        _require(fields[:3] == [{"Reference": {"offset": 0, "value": ref}},
                                {"Atom": {"offset": 5, "value": 2}},
                                {"Reference": {"offset": 6, "value": sketch_ref}}])
        _require(raw.startswith(_wide(ref) + b"\x82\x81" + _atom(sketch_ref)))
        _require(_name(self.entities[sketch_ref - 1]) == "PRTSketch")
        _require(self.objects[sketch_ref - 1]["head"][3:] == self.objects[fill["entity_id"]]["head"][3:])
        return sketch_ref - 1

    def children(self, eid, last):
        # One CADIR variant emits a List, the other two leading Atom fields.
        # The final counted item is the first schema selector, not an entity.
        fields, raw = self.record(eid)
        if raw[0] == 0x3B:
            group = fields[0]["List"]
            _require(group["offset"] == 0 and group["declared_count"] == len(group["items"]))
            entries = group["items"]
        else:
            _require(raw[0] == 0x3D and fields[0] == {"Atom": {"offset": 0, "value": 0x3D}})
            count = fields[1]["Atom"]["value"]
            _require(fields[1]["Atom"]["offset"] == 1)
            entries = fields[2:2 + count]
            _require(len(entries) == count)
        ids = [s["Reference"]["value"] - 1 for s in entries[:-1]]
        _require(len(set(ids)) == len(ids) and len(entries) <= 80)
        body = bytes([raw[0]]) + _atom(len(entries))
        for item, child in zip(entries, ids):
            _require(item["Reference"]["offset"] == len(body))
            body += b"\x81" + _atom(child + 1)
        ref = self.symbol(last)
        _require(entries[-1] == {"Reference": {"offset": len(body), "value": ref}})
        _require(raw.startswith(body + b"\x81" + _wide(ref)))
        return ids

    def ends(self, eid):
        fields, raw = self.record(eid)
        start, end = self.symbol("StartPoint"), self.symbol("EndPoint")
        a, b = (fields[i]["Atom"]["value"] for i in (1, 3))
        _require(fields == [{"Reference": {"offset": 0, "value": start}}, {"Atom": {"offset": 5, "value": a}},
                            {"Reference": {"offset": 7, "value": end}}, {"Atom": {"offset": 12, "value": b}},
                            "Terminator"])
        _require(a != b and len(_atom(a)) == 2 and raw == _wide(start) + _atom(a) + _wide(end) + _atom(b) + b"\xfe")
        return a - 1, b - 1

    def output(self, row):
        marker = _wide(self.symbol("OutputManager") - 1)
        raw = bytes.fromhex(row["value_payload"])
        selections = [s for s in row["value_schema_selections"] if s["name"] == "OutputManager"]
        _require(len(selections) == raw.count(marker) <= 1)
        if not selections:
            return False
        self.selector(selections[0], "OutputManager")
        _require(raw[selections[0]["offset"]:].startswith(marker + bytes.fromhex("82e8e00a37828102fe")))
        return True


def _project(origin, u, v, xy):
    p = tuple(o + x * xy[0] + y * xy[1] for o, x, y in zip(origin, u, v))
    _require(all(map(math.isfinite, p)))
    return p


def _support(row):
    data = _numbers(row, _SUPPORT, 9)
    u, v, origin = data[:3], data[3:6], data[6:]
    _require(all(abs(math.hypot(*axis) - 1) <= 1e-12 for axis in (u, v)))
    _require(abs(sum(x * y for x, y in zip(u, v))) <= 1e-12)
    normal = (u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0])
    return origin, u, v, normal


def _sketch(graph, fill, sketch):
    entities, objects = graph.entities, graph.objects
    ref = sketch + 1
    children = graph.children(sketch, "SolveManager")
    allowed = {"2DLine", "2DPoint", "SketchSupport", "ConstraintDYS", "SolveManager",
               "FeatureFSUR", "R7ProjectedGeometrySet"}
    for k in children:
        graph.record(k)
        _require(_name(entities[k]) in allowed and objects[k]["class_ref"] == ref)
    owned = {k for k, obj in objects.items() if obj.get("class_ref") == ref or
             obj["head"][-1:] == [{"Reference": ref}]}
    _require(set(children) == owned)
    support, = [k for k in children if _name(entities[k]) == "SketchSupport"]
    frame = _support(entities[support])
    points = {k: _numbers(entities[k], _POINT, 2) for k in children if _name(entities[k]) == "2DPoint"}
    lines, excluded, isolated = {}, [], set()
    for eid in children:
        row = entities[eid]
        if _name(row) != "2DLine":
            continue
        a, b = graph.ends(eid)
        x, y, dx, dy, t0, t1 = _numbers(row, _LINE, 6)
        _require(abs(math.hypot(dx, dy) - 1) <= 1e-12 and t1 - t0 > _EPS)
        if graph.output(row):
            # Later output geometry is an imported projection with a private
            # endpoint. A flag alone cannot justify omitting a sketch segment.
            parent = objects[a]["class_ref"] - 1
            _require(_name(entities[a]) == "R7Imported3DGeometry" and b in points and
                     parent in children and _name(entities[parent]) == "R7ProjectedGeometrySet")
            graph.record(a)
            _require(a in graph.children(parent, "ImportedGeometry"))
            _require(objects[eid]["head"][3:] == objects[b]["head"][3:] == [{"Reference": ref}] * 2)
            _require(fill["byte_offset"] < row["byte_offset"] < entities[b]["byte_offset"])
            excluded.append({"reason": "output_projection_to_isolated_point", "line_entity_id": eid,
                             "output_manager": True, "projected_set_entity_id": parent,
                             "imported_geometry_entity_id": a, "point_entity_id": b})
            isolated.add(b)
            continue
        _require(objects[eid]["head"][3:] == [{"Reference": ref}] and row["byte_offset"] < fill["byte_offset"])
        _require(a in points and b in points and all(objects[k]["head"][3:] == [{"Reference": ref}] for k in (a, b)))
        errors = [math.dist(points[k], (x + dx * t, y + dy * t)) for k, t in ((a, t0), (b, t1))]
        _require(all(error <= _EPS for error in errors) and math.dist(points[a], points[b]) > _EPS)
        pair = tuple(sorted((a, b)))
        _require(pair not in lines)
        lines[pair] = {"entity_id": eid, "byte_offset": row["byte_offset"], "start": a, "end": b,
                       "origin_2d": (x, y), "direction_2d": (dx, dy), "parameter_range": (t0, t1),
                       "endpoint_errors_mm": errors}
    _require(len(excluded) <= 1 and not isolated.intersection(k for pair in lines for k in pair))
    _require(len(lines) == 3 * len(fill["definition_schema_selections"]))
    return support, frame, points, lines, excluded


def _det(a, b, c):
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _cycles(points, lines):
    neighbors = {}
    for a, b in lines:
        neighbors.setdefault(a, set()).add(b)
        neighbors.setdefault(b, set()).add(a)
    _require(all(len(v) == 2 for v in neighbors.values()))
    cycles, seen = [], set()
    for line in sorted(lines.values(), key=lambda item: item["byte_offset"]):
        a, b = line["start"], line["end"]
        if a in seen:
            continue
        c, = neighbors[a] & neighbors[b]
        _require(not {a, b, c} & seen)
        area = _det(points[a], points[b], points[c]) / 2
        _require(math.isfinite(area) and abs(area) > _EPS)
        ids = [a, b, c] if area > 0 else [b, a, c]
        cycles.append(ids)
        seen.update(ids)
    _require(seen == neighbors.keys())
    # The two contours must be separated. Nested contours and touching edges
    # cannot be exported as two independent faces.
    left, right = cycles
    _require(any(all(_det(points[a], points[b], points[c]) < -_EPS * math.dist(points[a], points[b])
                     for c in other)
                 for ring, other in ((left, right), (right, left))
                 for a, b in zip(ring, ring[1:] + ring[:1])))
    return cycles


def _check_sheets(geo, triangles):
    """Cross-check any reader-emitted sheets against the independent sketch."""
    items = {kind: _index([z for z in geo.get(kind, ()) if z["id"].startswith(_SHEET)], "id")
             for kind in ("faces", "surfaces", "points", "vertices", "edges", "curves")}
    if not any(items.values()):
        return
    for triangle in triangles:
        tag = triangle["native_id"].split("#")[1]
        proof = triangle["evidence"]
        origin, u, v = proof["origin"], triangle["u_axis"], proof["v_axis"]
        face = items["faces"].pop(triangle["native_id"])
        _require(face["surface"] == f"{_SHEET}surface#{tag}")
        plane = items["surfaces"].pop(face["surface"])["geometry"]
        _require(plane["kind"] == "solved" and plane["value"]["kind"] == "plane")
        for label, xyz in (("origin", origin), ("normal", triangle["normal"]), ("u_axis", u)):
            _require(plane["value"][label] == dict(zip("xyz", xyz)))
        for eid, xyz in zip(proof["point_entity_ids"], triangle["points"]):
            vertex = items["vertices"].pop(f"{_SHEET}vertex#{tag}:{eid}")
            _require(vertex["point"] == f"{_SHEET}point#{tag}:{eid}")
            _require(items["points"].pop(vertex["point"])["position"] == dict(zip("xyz", xyz)))
        for line in proof["lines"]:
            suffix = f"{tag}:{line['byte_offset']}"
            edge = items["edges"].pop(f"{_SHEET}edge#{suffix}")
            _require(edge["ends"] == {key: f"{_SHEET}vertex#{tag}:{line[key]}" for key in ("start", "end")})
            _require(edge["carrier"]["curve"] == f"{_SHEET}curve#{suffix}")
            curve = items["curves"].pop(edge["carrier"]["curve"])
            _require(curve["parameter_range"] == edge["carrier"]["param_range"] == list(line["parameter_range"]))
            value = curve["geometry"]["value"]
            _require(curve["geometry"]["kind"] == "solved" and value["kind"] == "line")
            for key, base in (("origin", origin), ("direction", (0., 0., 0.))):
                expected = _project(base, u, v, line[key + "_2d"])
                _require(math.dist(expected, tuple(value[key][k] for k in "xyz")) <= 1e-12)
    _require(not any(items.values()))


def extract_planar_triangles(model: dict) -> list[dict]:
    """Return all verified CCW triangles or reject the entire declaration."""
    try:
        _require(model["units"]["length"] == "millimeter" and model["tolerances"]["linear"] == _EPS)
        native = model["native"]["catia"]
        fill, = [z for z in native["entity_records"] if _name(z) == "GSMFill"]
        graph = _Graph(native, fill)
        sketch = graph.boundary(fill)
        support, frame, points, lines, excluded = _sketch(graph, fill, sketch)
        origin, u, v, normal = frame
        triangles = []
        for index, ids in enumerate(_cycles(points, lines)):
            ring = [lines[tuple(sorted((a, b)))] for a, b in zip(ids, ids[1:] + ids[:1])]
            proof = {
                "object_graph": graph.id, "catalog": graph.catalog, "fill_entity_id": fill["entity_id"],
                "fill_byte_offset": fill["byte_offset"], "sketch_entity_id": sketch, "support_entity_id": support,
                "origin": origin, "v_axis": v, "point_entity_ids": ids, "points_2d": [points[k] for k in ids],
                "line_entity_ids": [line["entity_id"] for line in ring], "lines": ring,
                "excluded_output_lines": excluded, "endpoint_tolerance_mm": _EPS,
                "max_endpoint_error_mm": max(max(line["endpoint_errors_mm"]) for line in ring),
            }
            triangles.append({
                "native_id": f"{_SHEET}face#{fill['byte_offset']}:{index}",
                "points": [_project(origin, u, v, points[k]) for k in ids],
                "normal": normal, "u_axis": u, "evidence": proof,
            })
        _check_sheets(model["geometry"], triangles)
        return triangles
    except (KeyError, AttributeError, TypeError, IndexError, ArithmeticError, struct.error) as exc:
        raise ValueError("Incomplete or invalid native CATIA sketch boundary") from exc
