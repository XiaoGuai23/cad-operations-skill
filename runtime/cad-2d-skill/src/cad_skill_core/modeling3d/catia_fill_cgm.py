"""Read corroborated planar Fill and Split results from native CATIA CGM records.

A graph feature alone does not identify an exported sheet. Require a matching
plane, oriented trim cycles, independent shell records and native extents.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import struct

from .catia_topology import require


@dataclass(frozen=True)
class Frame:
    offset: int
    index: int
    kind: int
    flag: int
    token: int
    payload: bytes


def _cgm_segment(model: dict, part: Path) -> tuple[dict, bytes, int]:
    """Bind the single FINJPL containing the solid topology to the source file."""
    require(model["units"]["length"] == "millimeter" and model["units"]["angle"] == "radian")
    native = model["native"]["catia"]
    offsets = [item["frame"]["byte_offset"] for item in native["consolidated_class60_records"]]
    require(offsets and all(type(x) is int and x >= 0 for x in offsets) and len(set(offsets)) == len(offsets))
    low, high = min(offsets), max(offsets)
    block, = [b for b in native["finjpl_segments"] if b["byte_offset"] <= low and high < b["byte_offset"] + b["byte_len"]]
    start, size = block["byte_offset"], block["byte_len"]
    require(type(start) is int and type(size) is int and start >= 0 and 12 <= size <= 64 << 20)
    require(block["name"] == "CATProjectFlags" and len(block["data"]) == 2 * size)
    with Path(part).open("rb") as stream:
        stream.seek(start)
        raw = stream.read(size)
    require(len(raw) == size and raw.startswith(b"FINJPL  \x01\x01\x00\x01") and raw == bytes.fromhex(block["data"]))
    require(all(raw[pos - start + 2:pos - start + 3] == b"\x60" for pos in offsets))
    return native, raw, start


def _frame_run(raw: bytes, start: int, count: int) -> list[Frame]:
    """Read a contiguous run of explicit delta-tagged frames. Offsets are segment-local."""
    require(type(start) is int and start >= 0 and type(count) is int and 1 <= count <= 512)
    index, frames = 0, []
    for _ in range(count):
        require(start + 5 <= len(raw))
        code, flag, kind, size, token = raw[start:start + 5]
        width = code - 0xb2
        require(0 <= width <= 2 and flag in (3, 0x13, 0x23, 0x43, 0x83, 0x93))
        pos = start + 5 + width
        require(size > 0 and pos + size <= len(raw))
        if width:
            require(token == width * 4)
            delta = int.from_bytes(raw[start + 5:pos], "little")
        else:
            require(token & 3 == 1)
            delta = token >> 2
        require(delta > 0)
        index += delta
        frames.append(Frame(start, index, kind, flag, token, raw[pos:pos + size]))
        start = pos + size
    return frames


def _references(frame: Frame) -> tuple[int, ...]:
    """Read a counted list of backward and owned-child references in a local run."""
    data = frame.payload
    require(len(data) >= 2 and 0x81 <= data[0] <= 0xbf)
    cursor, refs = 1, []
    for _ in range(data[0] - 0x80):
        require(cursor < len(data))
        value = data[cursor]
        cursor += 1
        if value in (4, 8, 12):
            width = value // 4
            require(cursor + width <= len(data))
            distance = int.from_bytes(data[cursor:cursor + width], "little")
            cursor += width
            require(distance > 0)
            target = frame.index - distance
        else:
            require(value & 3 in (1, 3) and value != 1)
            target = frame.index + 1 + (value >> 2) if value & 2 else frame.index - (value >> 2)
        refs.append(target)
    return tuple(refs)


def _circle_parameters(record: dict, part: Path) -> tuple[float, float, float, float]:
    """Bind the single closed sketch circle to its typed numeric payload and file."""
    selection, = record["value_schema_selections"]
    packet, = [d["Numeric"] for d in record["value_packets"] if "Numeric" in d]
    require(selection["name"] == "Radius" and {"Numeric": packet} in selection["packets"])
    require(packet["type_selector"] == 2020 and packet["layout_atom"] == 8 and packet["value_atom"] == 1)
    require(len(packet["items"]) == 7 and len(record["value_payload"]) <= 8192)
    payload = bytes.fromhex(record["value_payload"])
    size, offset = record["byte_len"], record["byte_offset"]
    require(type(size) is int and type(offset) is int and 0 < len(payload) <= size <= 8192 and offset >= 0)
    with Path(part).open("rb") as stream:
        stream.seek(offset)
        data = stream.read(size)
    require(len(data) == size and data.count(payload) == 1)
    result = []
    previous = None
    for item in packet["items"]:
        ((kind, field),) = item.items()
        pos = field["offset"]
        require(type(pos) is int and pos >= 0 and (previous is None or previous == pos))
        if kind == "Binary64":
            encoded = b"\xe6" + struct.pack("<Q", field["bits"])
            value, = struct.unpack("<d", encoded[1:])
        else:
            encoded, value = {"ZeroLiteral": (b"\xe8", 0.), "UnitLiteral": (b"\xe7", 1.)}[kind]
        require(math.isfinite(value) and payload.startswith(encoded, pos))
        previous = pos + len(encoded)
        result.append(value)
    u, v, z, radius, start_angle, end_angle, closed = result
    require(z == 0 and 1e-6 < radius < 1e6 and start_angle == end_angle and closed == 1)
    return u, v, radius, start_angle


def _object_body(part: Path, row: dict) -> tuple[bytes, bytes]:
    """Read an object record's owner and field bytes independently of the decoded list."""
    size, offset = row["byte_len"], row["byte_offset"]
    require(type(size) is int and type(offset) is int and 16 <= size <= 65536 and offset >= 0)
    with Path(part).open("rb") as stream:
        stream.seek(offset)
        data = stream.read(size)
    require(len(data) == size and data.startswith(b"|\x09" + struct.pack("<I", size)) and data[-1] == 0xfe)
    start = data.index(b"|\x0a", 6)
    require(start > 9 and struct.unpack_from("<I", data, start + 2) == (size - start,))
    return data[9:start], data[start + 6:]


def _disc_feature(native: dict, part: Path) -> tuple[dict, tuple[float, float, float, float]]:
    """Require one Fill of a single circular sketch and at most one direct Split."""
    def name(r):
        return r.get("compact_class", {}).get("name")

    entities = native["entity_records"]
    fill, = [r for r in entities if name(r) == "GSMFill"]
    graph, = [g for g in native["object_graphs"] if g["id"] == fill["object_graph"]]
    records = [r for r in entities if r["object_graph"] == graph["id"]]
    items = [r for r in native["object_graph_records"] if r["parent"] == graph["id"] and "entity_id" in r]
    catalog = [c for c in native["catalog_entries"] if c["parent"] == graph["catalog"]]
    by_id = {r["entity_id"]: r for r in records}
    meta = {r["entity_id"]: r for r in items}
    labels = {c["ordinal"] + 1: c["value"] for c in catalog}
    require(len(by_id) == len(records) == len(meta) == len(items) <= 50000 and len(labels) == len(catalog))

    def fields(key):
        require(type(key) is int and key > 0)
        require(meta[key]["entity_record"] == by_id[key]["id"] and by_id[key]["object_record"] == meta[key]["id"])
        return meta[key]["payload"]["fields"]

    def get(sequence, n, offset, kind="Reference"):
        value = sequence[n][kind]
        require(value["offset"] == offset and type(value["value"]) is int)
        return value["value"]

    props = fields(fill["entity_id"])
    boundary = get(props, 0, 0)
    require(labels[boundary] == "Boundary" and get(props, 1, 5, "Atom") == 2)
    sketch = get(props, 2, 6)
    require(name(by_id[sketch]) == "PRTSketch")
    parent, fill_data = _object_body(part, meta[fill["entity_id"]])
    require(fill_data.startswith(struct.pack("<BI3BI", 0x32, boundary, 0x82, 0x81, 0x80, sketch)))
    owner, body = _object_body(part, meta[sketch])
    require(parent == owner and labels[body[0] - 51] == "_FtrList")
    # An AtomVector decoder can read one extra attribute token after the list.
    # Use the actual source count, terminator and typed references.
    count = body[1] - 0x81
    require(0 < count <= 125 and body[2 + 6 * count] == 0x81)
    children = []
    for pos in range(2, 2 + 6 * count, 6):
        require(body[pos:pos + 2] == b"\x81\x80")
        children.append(struct.unpack_from("<I", body, pos + 2)[0])
    links = fields(sketch)[0]["List"]
    require(links["declared_count"] == len(links["items"]) in (count, count + 1))
    require(len(set(children)) == count and all(get(links["items"], i, 2 + 6 * i) == child
                                                for i, child in enumerate(children)))
    kinds = {key: name(by_id[key]) for key in children}
    require(set(kinds.values()) <= {"SolveManager", "SketchSupport", "FeatureFSUR", "2DCircle",
                                    "2DPoint", "ConstraintDYS"})
    circle, = [k for k, v in kinds.items() if v == "2DCircle"]
    fields(circle)
    owner, _ = _object_body(part, meta[circle])
    require(owner.startswith(b"\x80" + struct.pack("<I", sketch)))
    parameters = _circle_parameters(by_id[circle], part)

    splits = [r for r in entities if name(r) == "GSMSplit"]
    require(len(splits) <= 1)
    current = fill
    evidence = {
        "method": "native_cgm_circular_fill",
        "fill_entity_id": fill["entity_id"],
        "sketch_entity_id": sketch,
        "circle_entity_id": circle,
        "visibility_verified": False,
        "scope": "terminal_fill_or_split_only",
    }
    if splits:
        current, = splits
        require(current["object_graph"] == graph["id"])
        props = fields(current["entity_id"])
        target, cutting = get(props, 0, 0), get(props, 5, 18)
        require(labels[target] == "ToCut" and get(props, 1, 5, "Atom") == fill["entity_id"])
        require(labels[cutting] == "Cutting" and get(props, 6, 24, "Atom") == 2)
        cutter = get(props, 7, 25)
        require(cutter == get(props, 4, 12) and name(by_id[cutter]) == "FeatureREDGE")
        fields(cutter)
        owner, body = _object_body(part, meta[current["entity_id"]])
        require(owner == parent and body[:10] == struct.pack("<BIBI", 0x32, target, 0x80, fill["entity_id"]))
        ref = b"\x82\x81\x80" + struct.pack("<I", cutter)
        require(body[11:31] == ref + b"\x81\x32" + struct.pack("<I", cutting) + ref)
        evidence.update(cutter_entity_id=cutter, intermediate_fill_exported=False)
    require(isinstance(current["id"], str) and current["id"])
    evidence.update(feature_kind=name(current), feature_entity_id=current["entity_id"], native_id=current["id"])
    return evidence, parameters


def _sketch_start(raw: bytes, u: float, v: float, radius: float, angle: float) -> int:
    """Match the native closed curve preceding its own class 5B bounding record."""
    xyz = struct.pack("<3d", u, v, radius)
    found = []
    pos = raw.find(xyz)
    hits = 0
    while pos >= 0:
        hits += 1
        require(hits <= 4096)
        for width in (0, 1, 2):
            start = pos - (5 + width) - (1 + width)
            header = bytes((0xb2 + width, 3, 0x19, 50 + width))
            if start < 0 or raw[start:start + 4] != header:
                continue
            ref = raw[start + 5 + width:pos]
            require((width == 0 and ref[0] & 3 == 1 and ref[0] > 1)
                    or (width and ref[0] == width * 4 and int.from_bytes(ref[1:], "little") > 0))
            lo, hi, code, shift = struct.unpack_from("<2dBd", raw, pos + 24)
            if (code == 1 and lo == shift and abs(lo - angle * radius) < 1e-10
                    and abs(hi - lo - math.tau * radius) < 1e-10):
                found.append(start)
                require(len(found) == 1)
        pos = raw.find(xyz, pos + 1)
    require(len(found) == 1)
    return found[0]


def _matches(record: dict, frame: Frame, base: int) -> bool:
    return (record["byte_offset"] == frame.offset + base and record["flag"] == frame.flag
            and record["header_token"] == frame.token and record["width"] == 1
            and record["payload"] == frame.payload.hex())


def _envelope(native: dict, base: int, frame: Frame, center: tuple, normal: tuple, radius: float, pad: float) -> str:
    require(frame.kind == 0x5b and frame.flag == 0x13 and frame.payload[:1] == b"\x81")
    require(frame.payload[2:4] == b"\x05\x01" and len(frame.payload) in (29, 30))
    values = [p + sign * (pad if n else radius + pad)
              for p, n in zip(center, normal) for sign in (-1, 1)]
    require(frame.payload[4:28] == struct.pack("<6f", *values))
    record, = [item for item in native["consolidated_class5b5c_records"]
               if item["byte_offset"] == base + frame.offset]
    require(_matches(record, frame, base) and record["class"] == 0x5b)
    require(isinstance(record["id"], str) and record["id"])
    return record["id"]


def _shell(native: dict, base: int, shell: Frame, face: Frame) -> str:
    require(shell.kind == 0x61 and _references(shell) == (face.index,) and shell.payload[2:] == b"\0\3\3")
    record, = [item for item in native["consolidated_class61_records"]
               if item["frame"]["byte_offset"] == base + shell.offset]
    require(_matches(record["frame"], shell, base) and record["zero_prefix"] is True)
    require(isinstance(record["id"], str) and record["id"])
    require(record["roster_control"] == 3 and record["members"] == [{
        "encoding": "backward_distance", "orientation_bit": False, "value": shell.index - face.index}])
    return record["id"]


def _ring(native: dict, base: int, plane: Frame, arcs: tuple[Frame, Frame]) -> tuple[float, float, float, list]:
    """Require coincident charts, complementary half-periods and exact CADIR agreement."""
    ranges, ids = [], []
    parameters = None
    for arc in arcs:
        ref, u, v, radius, lo, hi, code, shift = struct.unpack("<B5dBd", arc.payload)
        require(ref & 3 == 1 and arc.index - (ref >> 2) == plane.index and code == 1)
        require(1e-6 < radius < 1e6 and all(math.isfinite(x) for x in (u, v, lo, hi, shift)))
        require(abs(hi - lo - math.pi * radius) < 1e-10 and abs(lo - shift - math.pi * radius / 2) < 1e-10)
        if parameters is not None:
            require((u, v, radius) == parameters)
        parameters = (u, v, radius)
        ranges.append((lo, hi))
        record, = [c for c in native["consolidated_circles"] if c["byte_offset"] == arc.offset + base]
        require(record["record_id"] == (ref >> 2) and record["layout"] == 50 and record["frame_token"] == arc.token)
        require(record["center_pair"] == [u, v] and record["radius"] == radius and record["range"] == [lo, hi])
        require(record["full_circle"] is False and record["chart_shift"] == shift)
        require(isinstance(record["id"], str) and record["id"])
        ids.append(record["id"])
    first, second = sorted(ranges)
    require(parameters is not None and abs(first[1] - second[0]) < 1e-10 and len(set(ids)) == 2)
    return parameters[0], parameters[1], parameters[2], ids


def _trim(loop: Frame, plane: Frame, arcs: tuple, edges: tuple, profiles: tuple, vertices: tuple,
          joins: tuple, ends: tuple, inner: bool) -> None:
    """Validate both oriented edge uses, their vertex incidence and curve ownership."""
    a, b = arcs
    left, right = edges
    require(_references(loop) == (a.index, left.index, b.index, right.index, plane.index))
    require(len(loop.payload) == (11 if inner else 10))
    require(loop.payload.endswith(b"\x82\x50\x1b\x01" if inner else b"\x82\xc1\x1b\x01"))
    for i, edge in enumerate(edges):
        curve, profile = arcs[i], profiles[i]
        require(_references(profile) == (curve.index,) and profile.payload[2:] == b"\x0f\x87")
        first, last = ends[2 * i:2 * i + 2]
        # Class 5E has an uncounted five-reference list and an orientation flag.
        packed = Frame(edge.offset, edge.index, edge.kind, edge.flag, edge.token, b"\x85" + edge.payload)
        require(len(edge.payload) == 6 and edge.payload[-1] == (0x21 if inner else 0x22))
        require(_references(packed) == (profile.index, vertices[i].index, vertices[1 - i].index,
                                        first.index, last.index))
        require(vertices[i].payload == bytes((4 * (joins[i].index - vertices[i].index) - 1, 0)))
        require(len(joins[i].payload) == 3 and set(_references(joins[i])) == {first.index, ends[3 - 2 * i].index})
        for j, endpoint in enumerate((first, last)):
            require(_references(endpoint) == (profile.index, curve.index))
            require(endpoint.payload[3:] == bytes((0x88 if bool(j) != inner else 0x84,)))


def _sketch_wire(native: dict, base: int, frames: list[Frame]) -> None:
    """Verify the full-circle wire's two edge uses close at the same parameter seam."""
    curve, bound, wire, profile, start, middle, end, seam, join, a, b, first, second = frames
    require(_references(bound) == (wire.index,) and _references(profile) == (curve.index,))
    require(_references(wire) == (first.index, second.index))
    for point in (start, middle, end):
        require(_references(point) == (profile.index, curve.index))
    require(_references(seam) == (start.index, end.index) and _references(join) == (middle.index,))
    for vertex, target in ((a, seam), (b, join)):
        require(vertex.payload == bytes((4 * (vertex.index - target.index) + 1, 0)))
    for edge, head, tail, left, right in ((first, a, b, start, middle), (second, b, a, middle, end)):
        require(len(edge.payload) == 6 and edge.payload[-1] in (1, 0x21))
        packed = Frame(edge.offset, edge.index, edge.kind, edge.flag, edge.token, b"\x85" + edge.payload)
        require(_references(packed) == (profile.index, head.index, tail.index, left.index, right.index))
    # Some long-reference circles are absent from the consolidated list. If
    # the reader also decoded this full circle it must match the raw frame.
    records = [c for c in native["consolidated_circles"] if c["byte_offset"] == curve.offset + base]
    if records:
        record, = records
        u, v, radius, lo, hi, _, shift = struct.unpack("<5dBd", curve.payload[-49:])
        require(record["center_pair"] == [u, v] and record["radius"] == radius and record["range"] == [lo, hi])
        require(record["full_circle"] is True and record["chart_shift"] == shift)


def _extract(native: dict, raw: bytes, base: int, part: Path) -> list[dict]:
    evidence, sketch = _disc_feature(native, part)
    split = evidence["feature_kind"] == "GSMSplit"
    start = _sketch_start(raw, *sketch)
    # The sketch wire, Fill and optional Split are consecutive records. The
    # split face reuses the same outer loop, rather than a second similar loop.
    frames = _frame_run(raw, start, 52 if split else 34)
    sketch_frames, body, tail = frames[:13], frames[13:32], frames[32:]
    require(bytes(f.kind for f in sketch_frames) == bytes.fromhex("19 5b 5c 24 06 06 06 05 05 5d 5d 5e 5e"))
    require(bytes(f.kind for f in body) == bytes.fromhex("5d 5d 5e 5e 27 19 19 5f 62 24 24 05 06 05 06 06 06 61 5b"))
    require(all(f.flag == (0x13 if f.kind == 0x5b else 3) for f in frames))
    _sketch_wire(native, base, sketch_frames)
    curve, wire_box = sketch_frames[:2]
    v0, v1, e0, e1, plane, a, b, face, loop, p0, p1, j0, t0, j1, t1, t2, t3, shell, box = body
    require(len(face.payload) == 4 and _references(face) == (plane.index, loop.index) and face.payload[-1] == 3)
    require(_references(box) == (shell.index,))
    _trim(loop, plane, (a, b), (e0, e1), (p0, p1), (v0, v1), (j0, j1), (t0, t1, t2, t3), False)
    u, v, radius, outer_ids = _ring(native, base, plane, (a, b))
    require(radius == sketch[2])
    x, y, z, u0, u1, v0, v1 = struct.unpack("<7d", plane.payload[2:])
    require(all(math.isfinite(i) and abs(i) <= 1e7 for i in (x, y, z, u0, u1, v0, v1)))
    require(u0 <= u - radius and u + radius <= u1 and v0 <= v - radius and v + radius <= v1)
    require(abs((u0 + u1) * 0.5 - u) < 1e-10 and abs((v0 + v1) * 0.5 - v) < 1e-10)
    # Only axis-aligned charts whose placement is independently confirmed by
    # the sketch and both native envelopes are supported. Signs define a basis.
    if plane.payload[:2] == b"\xb4\xe8":
        center, normal = (x + u, y, z + v), (0., -1., 0.)
        require((center[0], center[2]) == sketch[:2])
    else:
        require(plane.payload[:2] == b"\xd4\xe8")
        center, normal = (x + u, y + v, z), (0., 0., 1.)
        require((center[0], -center[1]) == sketch[:2])

    evidence.update(sketch_circle_offset=base + curve.offset, plane_offset=base + plane.offset,
                    sketch_box_id=_envelope(native, base, wire_box, center, normal, radius, 0.001),
                    fill_box_id=_envelope(native, base, box, center, normal, radius, 0.1),
                    fill_shell_id=_shell(native, base, shell, face), outer_arc_ids=outer_ids)
    inner_radius = 0.
    if split:
        require(bytes(f.kind for f in tail) == bytes.fromhex(
            "5b 5c 5b 19 24 06 06 5e 5d 05 19 24 06 06 5e 5d 05 62 5f 61"))
        (wire_box2, wire2, box2, c, p2, t4, t5, e2, v2, j2, d, p3, t6, t7,
         e3, v3, j3, loop2, face2, shell2) = tail
        require(_references(wire_box2) == (wire2.index,) and _references(box2) == (shell2.index,))
        require(len(face2.payload) == 6 and face2.payload[-1] == 3)
        require(_references(face2) == (plane.index, loop.index, loop2.index))
        _trim(loop2, plane, (c, d), (e2, e3), (p2, p3), (v2, v3), (j2, j3), (t4, t5, t6, t7), True)
        ui, vi, inner_radius, inner_ids = _ring(native, base, plane, (c, d))
        require((ui, vi) == (u, v) and inner_radius < radius and len(set(inner_ids + outer_ids)) == 4)
        evidence.update(split_box_id=_envelope(native, base, box2, center, normal, radius, 0.1),
                        split_shell_id=_shell(native, base, shell2, face2), inner_arc_ids=inner_ids)
        require(evidence["split_shell_id"] != evidence["fill_shell_id"])
        face, shell = face2, shell2
    else:
        # The next owner must start an independent shell. Never quietly emit
        # an intermediate disk on a missing or unrecognized Split feature.
        require(tail[0].kind == 0x5b and tail[1].kind == 0x61)
        require(_references(tail[0]) == (tail[1].index,) and tail[0].payload[2:4] == b"\x05\0")
    evidence.update(shell_offset=base + shell.offset, face_offset=base + face.offset)
    return [{"native_id": evidence["native_id"], "center": center, "normal": normal, "u_axis": (1., 0., 0.),
             "outer_radius": radius, "inner_radius": inner_radius, "evidence": evidence}]


def extract_planar_discs(model: dict, part: Path) -> list[dict]:
    """Return a uniquely corroborated terminal circular sheet or raise ValueError.

    A terminal feature does not establish CATIA display visibility. In particular
    an underlying unsplit Fill is never returned alongside the Split result.
    """
    try:
        return _extract(*_cgm_segment(model, part), part)
    except (KeyError, AttributeError, TypeError, IndexError, ArithmeticError, OSError, struct.error, ValueError) as exc:
        raise ValueError("Insufficient native evidence for a unique planar circular Fill or Split") from exc
