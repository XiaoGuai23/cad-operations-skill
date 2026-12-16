"""Read one supported CATIA V5 CATCGRCont review mesh.

Reads native CFV2 stream extents and compact SceneGraph draw records. Never
uses a STEP or CADIR as a geometry source. The triangles describe a cached
display body. This evidence does not certify analytic surfaces or CAD solids.
"""

from __future__ import annotations

from collections import defaultdict
from hashlib import sha256
import re
import struct

import numpy as np


from .catia_product import _PART_TAG, _PRODUCT_TAG

_MAX_PART = 128 << 20
_MAX_CONTAINER = 16 << 20
_MAX_DIRECTORY = 2 << 20
_MAX_TRIANGLES = 200_000
_MAX_LINES = 50_000
_MAX_INDICES = 600_000
_SURFACE_DATA = {b"": 0, b"32": 2, b"33": 26, b"34": 26, b"35": 18, b"38": 30}
_CURVE_DATA = {b"": 0, b"36": 2, b"37": 18}


def _require(ok, reason):
    if not ok:
        raise ValueError(reason)


class _Reader:
    def __init__(self, data, offset=0):
        self.data = data
        self.pos = offset

    def take(self, size):
        start = self.pos
        self.pos += size
        _require(size >= 0 and self.pos <= len(self.data), "truncated stream")
        return self.data[start:self.pos]

    def unpack(self, fmt):
        return struct.unpack(fmt, self.take(struct.calcsize(fmt)))

    def num(self):
        val = self.take(1)[0]
        return self.unpack("<I")[0] if val == 255 else val

    def check(self, expected):
        _require(self.take(len(expected)) == expected, f"unexpected record at {self.pos}")


def _stream(data, name, identifier=None):
    """Read only a named stream by CFV2 directory name and optional child id."""
    magic = b"V5_CFV2\0"
    _require(data[:8] == magic, "missing CFV2 header")
    offset, length = struct.unpack_from(">II", data, 8)
    _require(offset + length == len(data) and offset >= 64, "invalid CFV2 directory")
    _require(80 <= length <= _MAX_DIRECTORY, "oversized stream directory")
    table = data[offset:]
    _require(table.startswith(b"CATIA_V5 CB0001\0"), "unsupported CFV2 directory type")
    _require(table[-12:] == struct.pack(">I", length) + b"CB__END\0", "invalid CFV2 footer")
    encoded = name.encode("utf-16-be")
    marker = struct.pack(">H", len(encoded) + 2) + encoded + b"\0\0"
    found = []
    for match in re.finditer(re.escape(marker), table):
        start = match.end() - 2
        if start + 88 > length - 12:
            continue
        span, stream_id, _, kind, size = struct.unpack_from(">HIHII", table, start + 4)
        count, = struct.unpack_from(">I", table, start + 84)
        if identifier is not None and identifier != stream_id:
            continue
        if kind not in (1, 2) or span != 86 + 20 * count:
            continue
        if identifier is None and name == "SceneGraph" and kind != 1:
            continue
        _require(not found and 0 < size <= min(len(data), _MAX_CONTAINER) and 0 < count <= 256,
                "duplicate or oversized stream")
        _require(start + span + 2 <= length - 12, "bad stream extent list")
        spans = []
        buffer = bytearray()
        for ix in range(count):
            pos, raw, stored, relative, flags = struct.unpack_from(">5I", table, start + 88 + 20 * ix)
            _require(raw == stored and flags == 0 and 64 <= pos < offset and pos + raw <= offset,
                    "unsupported or truncated stream extent")
            _require(relative == len(buffer) and len(buffer) + raw <= size, "overlapping stream extents")
            _require(raw > 0 and all(pos >= end or pos + raw <= begin for begin, end in spans),
                    "overlap in physical stream extents")
            spans.append((pos, pos + raw))
            buffer.extend(data[pos:pos + raw])
        _require(len(buffer) == size, "stream size mismatch")
        found.append((stream_id, bytes(buffer)))
    _require(len(found) == 1, f"expected one {name} stream, got {len(found)}")
    return found[0]


def _container(data, kind):
    pattern = kind.encode("ascii") + b"\0CATContainer\0"
    _require(data.count(pattern) == 1, f"ambiguous {kind} container")
    pos = data.index(pattern) + len(pattern)
    if kind == "CATSeeBodyCont":
        pos += 4
    uuid = struct.unpack_from(">4I", data, pos + 8)
    name = "Cont_" + "_".join(f"{value:x}" for value in uuid)
    return name, _stream(data, name)[1]


def _cgr_streams(data):
    name, cgr = _container(data, "CATCGRCont")
    index, directory = _stream(cgr, "SceneGraph")
    r = _Reader(directory)
    size, parent, count = r.unpack(">3I")
    _require(size == len(directory) and parent == index and count == 3, "unsupported scene group")
    streams, children = {}, set()
    for _ in range(count):
        start = r.pos
        span, child, kind, nchar = r.unpack(">IIHI")
        _require(2 < nchar <= 64 and child not in children, "invalid child directory")
        children.add(child)
        label = r.take(nchar - 2).decode("utf-16-be")
        r.check(b"\0\0")
        _require(r.pos == start + span and kind == 2 and label not in streams, "bad scene link")
        _require(label in {"SceneGraph", "MainDataStream", "SurfacicReps"}, "unexpected scene child")
        streams[label] = _stream(cgr, label, child)[1]
    _require(r.pos == size and set(streams) == {"SceneGraph", "MainDataStream", "SurfacicReps"},
            "unexpected scene stream")
    return name, streams["MainDataStream"], streams["SurfacicReps"]


def _mesh_body(scene):
    # A single size-delimited surface body is supported. Lines and standalone
    # annotations outside that packet are not part of this review mesh.
    blocks = []
    for m in re.finditer(rb"\x95\xff", scene):
        start = m.start()
        if start + 60 >= len(scene):
            continue
        length = struct.unpack_from("<I", scene, start + 2)[0]
        stop = start + length + 1
        if (stop <= len(scene) and length >= 60 and scene[start + 7:start + 10] == b"\x30\x04\x04"
                and scene[start + 41:start + 46] == b"\xff\xff\x02\x00\x01"
                and scene[stop - 8:stop] == b"\x10\x24\x04\xff\xff\x00\x00\x00"):
            _require(not blocks, "multiple surface-body packets")
            blocks.append((start, stop))
    _require(len(blocks) == 1, "expected one supported surface-body packet")
    start, stop = blocks[0]
    reader = _Reader(scene[start:stop], 37)
    tag, = reader.unpack("<I")
    reader.take(5)
    return tag, reader


def _positions(r):
    count, normal_count = r.num(), r.num()
    _require(3 <= count <= 65536 and 0 < normal_count <= count, "invalid display vertex count")
    r.check(bytes(4))
    codes = np.frombuffer(r.take((count + 3) // 4), dtype=np.uint8)
    codes = ((codes[:, None] >> np.arange(0, 8, 2)) & 3).reshape(-1)[:count]
    # Two-bit entries denote a repeated prefix of the previous XYZ triple.
    lengths = np.array([3, 0, 1, 2])[codes]
    nvalues = r.num()
    _require(lengths[0] == 3 and lengths.sum() == nvalues, "unmatched coordinate payload")
    values = np.frombuffer(r.take(4 * nvalues), dtype="<f4")
    _require(np.isfinite(values).all(), "nonfinite mesh coordinates")
    ends = np.cumsum(lengths)
    xyz = np.empty((count, 3), dtype=float)
    for i in range(3):
        index = np.maximum.accumulate(np.where(lengths > 2 - i, ends + i - 3, -1))
        xyz[:, i] = values[index]
    r.take(2 * r.num())
    r.take((normal_count + 1) // 2)
    scalar, = r.unpack("<f")
    _require(np.isfinite(scalar) and scalar > 0, "invalid graphic parameter")
    r.check(b"\x00\x04\x02\x0a")
    return xyz, scalar


def _facets(r):
    face_count = r.num()
    _require(0 < face_count <= 20000, "unsupported face count")
    sets = []
    total = 0
    normals = []
    for _ in range(face_count):
        _require(r.num() == 1, "unsupported facet batch count")
        mode = r.take(1)[0]
        _require(mode & 0xf0 == 0x40, "unsupported triangle index width")
        ntri, nstrips, nfans = [r.num() if mode & flag else 0 for flag in (1, 2, 4)]
        count = r.num()
        total += count
        _require(total <= _MAX_INDICES and nstrips + nfans <= 16_384, "oversized triangle index array")
        _require(3 <= count <= len(r.data) // 2 and (ntri + nstrips + nfans) * 3 <= count,
                "invalid facet lengths")
        normals.append(r.unpack("<3f") if mode & 8 else None)
        sizes = [r.num() for _ in range(nstrips + nfans)]
        _require(sum(sizes) + 3 * ntri == count and all(s >= 3 for s in sizes), "primitive sizes disagree")
        indices = np.frombuffer(r.take(count * 2), dtype=">u2").astype(np.int32)
        triangles = [indices[:3 * ntri].reshape(-1, 3)]
        pos = 3 * ntri
        for index, size in enumerate(sizes):
            pts = indices[pos:pos + size]
            if index < nstrips:
                row = np.column_stack((pts[:-2], pts[1:-1], pts[2:]))
                row[1::2, :2] = row[1::2, 1::-1]
            else:
                row = np.column_stack((np.full(size - 2, pts[0], dtype=np.int32), pts[1:-1], pts[2:]))
            triangles.append(row)
            pos += size
        sets.append(np.vstack(triangles))
    r.take(8 * face_count)
    _require(sum(map(len, sets)) <= _MAX_TRIANGLES, "display triangle limit")
    return sets, normals


def _polylines(r):
    lines, total = [], 0
    for kind in (1, 2, 6):
        r.check(bytes([1, kind]))
        n = r.num()
        _require(0 < n <= _MAX_LINES, "unsupported graphic item count")
        if kind == 6:
            vertices = []
            for _ in range(n):
                r.check(b"\x05\x08\x01")
                vertices.append(r.unpack("<3f"))
        else:
            for _ in range(n):
                r.check(b"\x02")
                count = r.num()
                total += count
                _require(count >= 2 and total <= _MAX_INDICES and len(lines) < _MAX_LINES,
                        "degenerate or oversized edge polyline")
                lines.append(np.frombuffer(r.take(count * 2), dtype=">u2").astype(np.int32))
        r.check(b"\x10\x24\x04\xff\xff\x00\x00\x00")
    _require(r.pos == len(r.data), "unconsumed display packet")
    return lines, np.asarray(vertices)

def _support(r, size, formats):
    _require(size <= 30, "oversized support data")
    value = r.take(size)
    _require(formats.get(value[:2]) == size, "unsupported graphic support")
    if size:
        _require(np.isfinite(np.frombuffer(value[2:], dtype=">f4")).all(), "nonfinite support")
    return value


def _records(sur, nfaces, nedges, nvertices):
    r = _Reader(sur)
    _require(r.num() == len(sur), "SurfacicReps length mismatch")
    r.take(4)
    r.check(b"\xa5\xd4\x68\x53\x00")
    faces, edges, vertices = [], [], []
    for i in range(nfaces):
        tag, nbytes = r.unpack("<IH")
        payload = _support(r, nbytes, _SURFACE_DATA)
        bounds = r.unpack("<10f")
        flag = r.take(1)[0]
        _require(flag in (1, 255) and np.isfinite(bounds).all(), "invalid surfacic record")
        faces.append(dict(index=i, tag=tag, payload=payload.hex(), box_center=bounds[:3],
                          box_half_width=bounds[3:6], flag=flag))
    for i in range(nedges):
        r.check(b"\x60")
        tag, nbytes = r.unpack("<IH")
        payload = _support(r, nbytes, _CURVE_DATA)
        sides = [r.num(), r.num()]
        _require(max(sides) < nfaces and sides[0] != sides[1], "unbound or one-sided edge")
        edges.append(dict(index=i, tag=tag, payload=payload.hex(), faces=sides))
    for i in range(nvertices):
        r.check(b"\x54")
        tag, nbytes = r.unpack("<IH")
        _require(nbytes == 0, "unsupported vertex record")
        vertices.append(dict(index=i, tag=tag))
    _require(r.pos == len(sur), "unconsumed SurfacicReps records")
    for rows in (faces, edges, vertices):
        _require(len(set(x["tag"] for x in rows)) == len(rows), "duplicate surface/edge/vertex tag")
    return faces, edges, vertices


def _boundary(triangles):
    # Use integer keys with two 16-bit fields. Coordinate duplicates have
    # already been welded only at exactly equal stored binary32 triples.
    a = triangles.astype(np.uint64).reshape(-1)
    b = np.roll(triangles, -1, axis=1).astype(np.uint64).reshape(-1)
    directs = (a << 16) | b
    reverse = (b << 16) | a
    outside = np.setdiff1d(directs, reverse, assume_unique=True)
    return {(int(k) >> 16, int(k) & 65535) for k in outside}


def _oriented_loops(border, incident, edges, lines, xyz, normal):
    """Recover each coedge direction only by exact cancellation of every segment."""
    outgoing = {}
    for i in incident:
        p = lines[i].tolist()
        sense = 1 if (p[0], p[1]) in border else -1
        u, v = edges[i]["vertices"][::sense]
        if sense > 0:
            _require("forward_face" not in edges[i], "same sense on both sides")
        else:
            p.reverse()
        for pair in zip(p, p[1:]):
            _require(pair in border, "missing segment in oriented triangle boundary")
            border.remove(pair)
        _require(u != v and u not in outgoing, "ambiguous edge use")
        outgoing[u] = (v, i, sense)
    _require(not border and {t[0] for t in outgoing.values()} == set(outgoing), "incomplete or open loop")
    loops = []
    for start in sorted(outgoing):
        if start not in outgoing:
            continue
        u = start
        loop, samples = [], []
        while True:
            v, i, sense = outgoing.pop(u)
            loop.append([u, v, i])
            samples.extend(lines[i][::sense][:-1])
            if v == start:
                break
            u = v
        signed_area = None
        if normal is not None:
            points = xyz[samples]
            signed_area = float(np.sum(np.cross(points, np.roll(points, -1, axis=0)) @ normal) / 2)
            _require(signed_area != 0 and np.isfinite(signed_area), "indeterminate planar loop sense")
        loops.append((signed_area, loop))
    if normal is not None:
        _require(sum(a > 0 for a, _ in loops) == 1, "ambiguous outer loop")
        loops.sort(reverse=True)
    else:
        _require(len(loops) == 1, "nonplanar face with multiple loops")
    return [loop for _, loop in loops], [area for area, _ in loops]


def _decode(data):
    """Return exact display-mesh arrays, CGR ids and native boundary evidence."""
    name, scene, sur = _cgr_streams(data)
    tag, r = _mesh_body(scene)
    _, visible = _container(data, "CATSeeBodyCont")
    identifiers = _Reader(visible)
    count, = identifiers.unpack("<I")
    _require(0 < count <= 4096 and identifiers.unpack(f"<{count}I").count(tag) == 1,
            "unmatched display body identifier")
    raw, scalar = _positions(r)
    facets, normals = _facets(r)
    lines, points = _polylines(r)
    faces, edges, vertices = _records(sur, len(facets), len(lines), len(points))
    xyz, remap = np.unique(raw, axis=0, return_inverse=True)
    remap = remap.reshape(-1)
    _require(max(t.max() for t in facets) < len(raw) and max(line.max() for line in lines) < len(raw),
            "mesh index out of range")
    lines = [remap[line] for line in lines]
    facets = [remap[tri] for tri in facets]
    triangles = np.vstack(facets)
    _require(len(np.unique(triangles)) == len(xyz), "orphan display vertex")
    vectors = np.cross(xyz[triangles[:, 1]] - xyz[triangles[:, 0]], xyz[triangles[:, 2]] - xyz[triangles[:, 0]])
    _require(np.all(np.linalg.norm(vectors, axis=1) > 0), "zero area display triangle")
    volume = float(np.einsum("ij,ij->i", xyz[triangles[:, 0]], vectors).sum() / 6)
    _require(np.isfinite(volume) and volume > 0, "invalid display volume")
    oriented = (triangles.astype(np.uint64) << 16) | np.roll(triangles, -1, axis=1).astype(np.uint64)
    _require(len(np.unique(oriented)) == oriented.size and not _boundary(triangles),
            "unmatched or repeated triangle edge")
    pointmap = {tuple(pt): i for i, pt in enumerate(points)}
    _require(len(pointmap) == len(points) and np.isfinite(points).all(), "ambiguous display vertex")
    for record, pt in zip(vertices, points):
        record["xyz"] = pt.tolist()
    incident = defaultdict(list)
    for i, edge in enumerate(edges):
        endpoints = [tuple(xyz[lines[i][j]]) for j in (0, -1)]
        _require(all(v in pointmap for v in endpoints), "polyline endpoint absent from point table")
        edge["vertices"] = [pointmap[v] for v in endpoints]
        for f in edge["faces"]:
            incident[f].append(i)
    _require(set(p for e in edges for p in e["vertices"]) == set(range(len(points))), "unused point")
    for i, face in enumerate(faces):
        samples = xyz[facets[i].reshape(-1)]
        lo, hi = samples.min(axis=0), samples.max(axis=0)
        stored = [*face["box_center"], *face["box_half_width"]]
        computed = np.float32(np.r_[(hi + lo) / 2, (hi - lo) / 2])
        _require(np.array_equal(stored, computed), "face extent disagrees with native mesh")
        normal = normals[i]
        _require((normal is not None) == (face["payload"] == "3332"), "planar record mismatch")
        if normal is not None:
            vertices3 = samples.reshape(-1, 3, 3)
            orientation = np.cross(vertices3[:, 1] - vertices3[:, 0], vertices3[:, 2] - vertices3[:, 0])
            _require(np.all(orientation @ normal > 0) and abs(np.linalg.norm(normal) - 1) <= 1e-6,
                    "invalid planar triangle winding")
        border = _boundary(facets[i])
        loops, areas = _oriented_loops(border, incident[i], edges, lines, xyz, normals[i])
        face.update(outward_loops=loops, mesh_plane_normal=normals[i], mesh_boundary_signed_areas_mm2=areas,
                    mesh_triangles=len(facets[i]))
        for loop in loops:
            for u, v, j in loop:
                if edges[j]["vertices"] == [u, v]:
                    edges[j]["forward_face"] = i
    _require(all("forward_face" in edge for edge in edges), "missing forward face")
    graph = dict(source_sha256=sha256(data).hexdigest(), container=name, body_tag=tag,
                 scope="native_CGR_cached_display_body_only", analytic_geometry_verified=False,
                 orientation_source="exact_directed_triangle_boundary_cancellation", header_scalar=scalar,
                 faces=faces, edges=edges, vertices=vertices,
                 display_triangle_count=len(triangles), display_volume_mm3=volume,
                 display_area_mm2=float(np.linalg.norm(vectors, axis=1).sum()/2),
                 loop_count=sum(len(f["outward_loops"]) for f in faces))
    arrays = dict(xyz=xyz, triangles=triangles, points=points, line_indices=np.concatenate(lines),
                  line_offsets=np.cumsum([0] + list(map(len, lines))),
                  face_offsets=np.cumsum([0] + list(map(len, facets))))
    return graph, arrays


def parse_cgr(data: bytes) -> tuple[dict, dict]:
    """Extract one cached review mesh. Do not feed this result to solid consumers."""
    _require(isinstance(data, bytes) and 64 <= len(data) <= _MAX_PART, "invalid CATPart byte count")
    _require(_PART_TAG in data and _PRODUCT_TAG not in data, "expected a native CATPart")
    try:
        with np.errstate(over="raise", invalid="raise"):
            return _decode(data)
    except (IndexError, KeyError, ArithmeticError, struct.error) as exc:
        raise ValueError("Invalid CATIA display data") from exc
