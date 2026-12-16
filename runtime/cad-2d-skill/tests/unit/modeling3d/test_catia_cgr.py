"""Synthetic CFV2 streams for the offline CGR display reader."""

from itertools import combinations
from math import sqrt
from struct import pack, pack_into

import numpy as np
import pytest

from cad_skill_core.modeling3d import catia_cgr as cgr


def _container(records, prefix=b"", split=None):
    data = bytearray(64)
    data[:8] = b"V5_CFV2\0"
    data.extend(prefix)
    directory = bytearray(b"CATIA_V5 CB0001\0" + bytes(64))
    for index, name, kind, blob in records:
        chunks = (blob[:39], blob[39:]) if index == split else (blob,)
        label = name.encode("utf-16-be")
        directory.extend(pack(">H", len(label) + 2) + label)
        rec = bytearray(88)
        pack_into(">HIHII", rec, 4, 86 + 20 * len(chunks), index, 0, kind, len(blob))
        pack_into(">I", rec, 84, len(chunks))
        used = 0
        for chunk in chunks:
            rec.extend(pack(">5I", len(data), len(chunk), len(chunk), used, 0))
            data.extend(chunk)
            used += len(chunk)
        directory.extend(rec)
    directory.extend(pack(">I", len(directory) + 12) + b"CB__END\0")
    pack_into(">II", data, 8, len(data), len(directory))
    return bytes(data + directory)


def _scene_group(items):
    body = bytearray()
    for index, name, _, _ in items:
        label = name.encode("utf-16-be")
        body.extend(pack(">IIHI", 16 + len(label), index, 2, len(label) + 2) + label + bytes(2))
    return pack(">3I", 12 + len(body), 42, len(items)) + body


def _tetrahedron(fault=""):
    points = np.array([[0., 0., 0.], [1., 0., 0.], [0., 1., 0.], [0., 0., 1.]])
    faces = [(0, 2, 1), (0, 1, 3), (0, 3, 2), (1, 2, 3)]
    normals = [(0, 0, -1), (0, -1, 0), (-1, 0, 0), (1 / sqrt(3),) * 3]
    edges = list(combinations(range(4), 2))
    main = bytearray(46)
    main[0:2] = b"\x95\xff"
    main[7:10] = b"\x30\x04\x04"
    main[37:41] = pack("<I", 9876)
    main[41:46] = b"\xff\xff\x02\x00\x01"
    main.extend(b"\x04\x04" + bytes(4) + b"\x00\x0c")
    coords = points.copy()
    if fault == "nonfinite":
        coords[2, 0] = np.inf
    main.extend(coords.astype("<f4").tobytes())
    main.extend(bytes(3) + pack("<f", .01) + b"\x00\x04\x02\x0a\x04")
    sur = bytearray(b"\xff" + bytes(8) + b"\xa5\xd4\x68\x53\x00")
    for i, (tri, normal) in enumerate(zip(faces, normals)):
        if i == 0 and fault == "normal":
            normal = (0, 0, 1)
        if i == 0 and fault == "winding":
            tri = tri[::-1]
        if i == 0 and fault == "index":
            tri = (0, 2, 4)
        if i == 0 and fault == "degenerate":
            tri = (1, 2, 1)
        mode = (0x49, 0x4a, 0x4c, 0x49)[i]
        main.extend(bytes([1, mode, 1, 3]) + pack("<3f", *normal))
        if mode != 0x49:
            main.extend(b"\x03")
        main.extend(pack(">3H", *tri))
        center = points[list(faces[i])].max(axis=0) / 2
        if i == 0 and fault == "bounds":
            center[2] = 1
        tag = 13 if fault == "duplicate" else 13 + i
        sur.extend(pack("<IH", tag, 2) + b"32" + pack("<10fB", *center, *center, 0, 0, 0, 1, 1))
    main.extend(bytes(32))
    style = b"\x10\x24\x04\xff\xff\0\0\0"
    for group, batch in enumerate((edges[:3], edges[3:]), 1):
        main.extend(bytes([1, group, len(batch)]))
        for i, edge in enumerate(batch):
            sides = [j for j, face in enumerate(faces) if set(edge) <= set(face)]
            if i == 0 and group == 1:
                if fault == "pairing":
                    sides = [2, 3]
                if fault == "same_face":
                    sides = [1, 1]
                if fault == "endpoint":
                    edge = (0, 2)
            main.extend(b"\x02\x02" + pack(">2H", *edge))
            sur.extend(b"\x60" + pack("<IH", group * 100 + i, 2) + b"36" + bytes(sides))
        main.extend(style)
    main.extend(b"\x01\x06\x04")
    for i, point in enumerate(points):
        if i == 3 and fault == "point":
            point = (0, 0, 1.000001)
        main.extend(b"\x05\x08\x01" + pack("<3f", *point))
        sur.extend(b"\x54" + pack("<IH", 1234 + i, 0))
    main.extend(style)
    pack_into("<I", main, 2, len(main) - 1)
    if fault == "two_bodies":
        main *= 2
    if fault == "trailing":
        sur.extend(b"\x01")
    pack_into("<I", sur, 1, len(sur))
    children = [(43, "SceneGraph", 2, bytes(9)), (44, "MainDataStream", 2, main), (45, "SurfacicReps", 2, sur)]
    group = _scene_group(children)
    inner = _container([(42, "SceneGraph", 1, group), *children], split=44)
    root = cgr._PART_TAG + b"CATCGRCont\0CATContainer\0" + bytes(8) + pack(">4I", 10, 11, 12, 13)
    root += b"CATSeeBodyCont\0CATContainer\0" + bytes(12) + pack(">4I", 21, 22, 23, 24)
    if fault == "product":
        root += cgr._PRODUCT_TAG
    if fault == "ambiguous":
        root *= 2
    vis = pack("<II", 1, 8765 if fault == "hidden" else 9876)
    return _container([(72, "Cont_a_b_c_d", 2, inner), (88, "Cont_15_16_17_18", 2, vis)], root, split=72)


def test_byte_only_review_mesh_has_directed_native_loops():
    graph, arrays = cgr.parse_cgr(_tetrahedron())
    assert graph["scope"] == "native_CGR_cached_display_body_only"
    assert graph["analytic_geometry_verified"] is False
    assert graph["display_triangle_count"] == graph["loop_count"] == 4
    assert graph["display_volume_mm3"] == pytest.approx(1 / 6)
    assert graph["display_area_mm2"] == pytest.approx(1.5 + sqrt(3) / 2)
    assert len(graph["edges"]) == 6
    for row in graph["faces"]:
        loop, = row["outward_loops"]
        assert len(loop) == 3
        for (u, v, i), (next_u, _, _) in zip(loop, loop[1:] + loop[:1]):
            edge = graph["edges"][i]
            assert v == next_u and row["index"] in edge["faces"]
            assert (edge["vertices"] == [u, v]) == (edge["forward_face"] == row["index"])
            segment = slice(*arrays["line_offsets"][i:i+2])
            polyline = arrays["xyz"][arrays["line_indices"][segment]]
            np.testing.assert_array_equal(polyline, arrays["points"][edge["vertices"]])


@pytest.mark.parametrize("fault", [
    "nonfinite", "normal", "winding", "index", "degenerate", "bounds", "duplicate", "pairing",
    "same_face", "endpoint", "point", "two_bodies", "trailing", "product", "ambiguous", "hidden",
])
def test_malformed_display_data_cannot_be_published(fault):
    with pytest.raises(ValueError):
        cgr.parse_cgr(_tetrahedron(fault))


@pytest.mark.parametrize("limit", ["_MAX_PART", "_MAX_CONTAINER", "_MAX_DIRECTORY", "_MAX_LINES",
                                   "_MAX_INDICES", "_MAX_TRIANGLES"])
def test_size_limits_fail_closed(monkeypatch, limit):
    monkeypatch.setattr(cgr, limit, 2)
    with pytest.raises(ValueError):
        cgr.parse_cgr(_tetrahedron())


def test_invalid_extent_and_truncated_stream():
    content = _tetrahedron()
    for position in (0, 8, 11, 50, len(content) - 13, len(content) - 1):
        with pytest.raises(ValueError):
            cgr.parse_cgr(content[:position])
    bad = bytearray(content)
    label = "Cont_a_b_c_d".encode("utf-16-be")
    record = bad.index(label) + len(label)
    pack_into(">I", bad, record + 108, 2)
    with pytest.raises(ValueError):
        cgr.parse_cgr(bytes(bad))
