"""Native Fill proof with a synthetic asymmetric sheet and a synthetic sketch."""

import json
import struct

import numpy as np
import pytest

from cad_skill_core.modeling3d.catia_fill_rectangle import (
    _foreign_target, _sheet, extract_planar_rectangles,
)


def _d(*numbers):
    return struct.pack(f"<{len(numbers)}d", *numbers)


def _u(number):
    return struct.pack("<I", number)


def _frame(kind, data, *, token=5, flag=3):
    return bytes((0xb2, flag, kind, len(data), token)) + data


def _segment(compact):
    """x in [-3,7], z in [2,6], y = -9. Parameter knot origin is 13."""
    plane = b"\x08\xed\x1b" + _d(-9) if compact else b"\xb4\xed" + _d(-9, -3, 7, 2, 6)
    rows = [
        _frame(0x27, plane, token=45),
        _frame(0x18, b"\x05\x08" + _d(-2, -3, 4, 0, -1)),
        _frame(0x18, b"\x09\x88" + _d(-5, 2, 2)),
        _frame(0x18, b"\x0d\x48" + _d(-2, 7, 4)),
        _frame(0x21, b"\x11\x1e" + _d(10) + b"\x05\x09\x0c" + _d(13, 23, -3, 6, 7, 6)),
        _frame(0x61, bytes.fromhex("8103001303"), token=9),
        _frame(0x5f, bytes.fromhex("821d0305")),
        _frame(0x62, bytes.fromhex("891d0b1923153b1153218441df0601")),
    ]
    for i in range(4):
        rows.append(_frame(0x5d, b"\x03\x00"))
        rows.append(_frame(5, bytes.fromhex(("820b53", "82090f", "820d0f", "820d0f")[i])))
        edge = ("03090f070b21", "03090f0b0722", "03090f0b0722", "0309510b0722")[i]
        rows.append(_frame(0x5e, bytes.fromhex(edge)))
        span = b"\x87" if i < 3 else b"\x84" + _d(13, 23)
        rows.append(_frame(0x24, bytes([129, 45+20*i, 15]) + span))
        for j in range(2):
            end = bytes([136-4*j]) if i < 3 else b"\x80" + _d(10*j) + b"\x05"
            rows.append(_frame(6, bytes([130, 5+4*j, 49+20*i+4*j]) + end))
    box = struct.pack("<6f", -3.1, 7.1, -9.1, -8.9, 1.9, 6.1)
    rows.append(_frame(0x5b, bytes.fromhex("81710501") + box + b"\x03", token=9, flag=19))
    return rows


def _dictionary():
    """Create the ordinal-linked entity and graph tables in native byte order."""
    raw = bytearray()
    native = dict(catalog_entries=[], entity_records=[], object_graph_records=[],
                  object_graphs=[dict(id="graph", catalog="catalog")])
    names = ["PRTSketch", "GSMFill", "SketchSupport", "2DLine", "2DPoint",
             "Boundary", "_FtrList", "StartPoint", "EndPoint", "MngFlgs"]
    for i, name in enumerate(names):
        native["catalog_entries"].append(dict(id=name, parent="catalog", value=name, ordinal=i, byte_offset=len(raw)))
        raw.extend(bytes([1+len(name)]) + name.encode())

    def scalar(x):
        return b"\xe6" + _d(x)

    def record(code, payload):
        return bytes((124, code)) + _u(6+len(payload)) + payload

    children = [21, 22, 23, 24, 25, 26, 27]
    members = b"".join(b"\x81\x80" + _u(k) for k in children)
    rows = [
        (19, "GSMFill", b"\x32" + _u(6) + b"\x82\x81\x80" + _u(20), b""),
        (20, "PRTSketch", b"\x3a\x88" + members + b"\x81", b""),
        (21, "SketchSupport", b"", bytes.fromhex("e8e007378a81e7e8e8e8e8e7e8") + scalar(-9) + b"\xe8\xfe"),
    ]
    for i, x in enumerate((-3, 7)):
        a = 23 + 3*i
        line = bytes.fromhex("e8e407378881") + scalar(x) + bytes.fromhex("e8e8e9") + scalar(-6) + scalar(-2) + b"\xe7\xfe"
        rows.append((a-1, "2DLine", b"\x3b\x80" + _u(a) + b"\x3c\x80" + _u(a+1), line))
        for j, z in enumerate((6, 2)):
            rows.append((a+j, "2DPoint", b"", bytes.fromhex("e8e407378381") + scalar(x) + scalar(z) + b"\xfe"))
    objects = []
    for ordinal, (key, name, body, values) in enumerate(rows):
        tag = bytes([52+names.index(name)])
        prefix = b"\0\0" + tag
        d = record(6, prefix + b"\xea" + _u(key) + tag)
        v = record(7, values)
        block = record(5, b"\0" + d + v + bytes(6))
        native["entity_records"].append(dict(
            id=f"entity{key}", object_record=f"record{key}", object_graph="graph", ordinal=ordinal,
            entity_id=key, byte_offset=len(raw), byte_len=len(block), definition_len=len(d),
            definition_prefix=prefix.hex(), definition_suffix=tag.hex(), record_suffix=bytes(6).hex(),
            value_len=len(v), value_payload=values.hex(), compact_class=dict(name=name, ordinal=names.index(name), entry=name)))
        raw.extend(block)
        parent = b"\x14\x01" + tag + b"\x80" + _u(20 if key in children else 18)
        objects.append((key, record(9, parent + record(10, body + b"\xfe"))))
    for ordinal, (key, content) in enumerate(objects):
        native["object_graph_records"].append(dict(id=f"record{key}", entity_record=f"entity{key}", parent="graph",
                                                   byte_offset=len(raw), byte_len=len(content), entity_id=key, ordinal=ordinal))
        raw.extend(content)
    return native, raw


def _fixture(tmp_path, compact=False):
    native, raw = _dictionary()
    rows = _segment(compact)
    prefix = b"FINJPL  \x01\x01\x00\x01" + _frame(0x60, b"\x03")
    block = prefix + b"".join(rows)
    start = len(raw)
    native["finjpl_segments"] = [dict(name="CATProjectFlags", byte_offset=start, byte_len=len(block), data=block.hex())]
    native["consolidated_class60_records"] = [dict(frame=dict(byte_offset=start+12))]
    offsets = [start+len(prefix)+sum(map(len, rows[:i])) for i in range(len(rows))]

    def frame(i):
        return dict(byte_offset=offsets[i], flag=rows[i][1], header_token=rows[i][4], payload=rows[i][5:].hex())

    plane = dict(byte_offset=offsets[0], selector=237, payload=dict(kind="scalar_lane", values=[-9, -3, 7, 2, 6]))
    native["consolidated_plane_carriers"] = [] if compact else [plane]
    native["consolidated_parameter_points"] = [
        dict(byte_offset=offsets[i], control=control, operand=dict(encoding="inline", value=i), payload=dict(
            kind="five_scalars" if i == 1 else "three_scalars", values=values))
        for i, (control, values) in enumerate([(8, [-2, -3, 4, 0, -1]), (136, [-5, 2, 2]), (72, [-2, 7, 4])], 1)
    ]
    member = dict(encoding="owned_child", orientation_bit=True, value=0)
    native["consolidated_class61_records"] = [dict(frame=frame(5), members=[member], roster_control=3, zero_prefix=True)]
    enc = ["backward_distance", "owned_child"] * 4 + ["backward_distance"]
    packet = dict(kind="counted", tail="8441df0601", references=[7, 2, 6, 8, 5, 14, 4, 20, 8], reference_encodings=enc)
    native["consolidated_owner_packets"] = [
        dict(id="owner", face_node=dict(frame=frame(6), target=7, target_encoding="compact", terminal="0305"), frame=frame(7), payload=packet)
    ]
    native["consolidated_class5b5c_records"] = [{"class": 91, **frame(32)}]
    edges, vertices = [], []
    for i in range(4):
        v = 8+6*i
        j = (i+1) % 4
        edges.append(dict(id=f"e{i}", byte_offset=offsets[v+2], allocation_owner="owner", allocation_ordinal=2+6*i,
                          endpoint_records=[offsets[v], offsets[8+6*j]], vertices=[f"v{i}", f"v{j}"],
                          parameter_selectors=[2, 1] if i else [1, 2], tail=34 if i else 33))
        vertices.append(dict(id=f"v{i}", allocation_owner="owner", endpoint_record=offsets[v], incident_edge_nodes=[f"e{i}", f"e{(i-1)%4}"]))
    native["consolidated_vertex_identities"] = vertices
    native["consolidated_edge_nodes"] = edges
    bounds = dict(kind="loops", outer=[dict(curve=dict(picks=dict(kind="unread")))], inner=[])
    op = dict(kind="patch", value=dict(bounds=bounds))
    feature = dict(id="test-fill", native_ref="record19", definition=dict(operation=op))
    model = dict(native=dict(catia=native), design=dict(features=[feature]), units=dict(length="millimeter", angle="radian"))
    path = tmp_path / "input.CATPart"
    path.write_bytes(raw+block)
    return model, path


@pytest.mark.parametrize("compact", [False, True])
def test_recovers_only_the_sketch_backed_counterclockwise_sheet(tmp_path, compact):
    model, part = _fixture(tmp_path, compact)
    sheet, = extract_planar_rectangles(model, part)
    assert sheet["native_id"] == "test-fill"
    assert sheet["points"] == [(-3., -9., 6.), (-3., -9., 2.), (7., -9., 2.), (7., -9., 6.)]
    a, b, c, _ = np.array(sheet["points"])
    assert np.array_equal(np.cross(b-a, c-b), 40 * np.array(sheet["normal"]))
    assert sheet["u_axis"] == (1., 0., 0.)
    evidence = sheet["evidence"]
    assert evidence["suppression"] == evidence["visibility"] == "unknown"
    assert len(evidence["cgm"]["edge_offsets"]) == 4 and len(evidence["sketch"]["lines"]) == 2
    json.dumps(sheet, allow_nan=False)


@pytest.mark.parametrize("row,byte", [
    (0, -1), (1, -2), (2, 6), (3, 5), (4, 15), (4, -2), (5, 6), (6, 6), (7, 8),
    (8, 5), (9, -1), (10, 9), (11, -1), (12, 7), (16, 6), (22, -1), (28, 7),
    (29, -1), (31, -2), (32, 10), (32, 6),
])
def test_corrupted_carrier_bounds_or_loop_do_not_recover(row, byte):
    rows = _segment(False)
    changed = bytearray(rows[row])
    changed[byte] ^= 1
    rows[row] = bytes(changed)
    with pytest.raises(ValueError):
        _sheet(b"".join(rows))


def test_reject_ambiguous_sheet_or_truncation():
    rows = b"".join(_segment(True))
    for invalid in (rows+rows, rows[:-1], rows[:40]):
        with pytest.raises(ValueError):
            _sheet(invalid)


@pytest.mark.parametrize("defect", ["hole", "roster", "identity", "owner", "duplicate", "moved", "swapped", "point", "support", "bytes"])
def test_reject_unproven_or_conflicting_evidence(tmp_path, defect):
    model, part = _fixture(tmp_path)
    native = model["native"]["catia"]
    if defect == "hole":
        model["design"]["features"][0]["definition"]["operation"]["value"]["bounds"]["inner"].append({})
    elif defect == "identity":
        native["consolidated_vertex_identities"][1]["allocation_owner"] = "other"
    elif defect == "roster":
        native["consolidated_class61_records"][0]["members"][0]["orientation_bit"] = False
    elif defect == "owner":
        native["consolidated_edge_nodes"][0]["allocation_owner"] = "other"
    elif defect == "duplicate":
        native["consolidated_owner_packets"] *= 2
    elif defect == "moved":
        native["consolidated_parameter_points"][1]["payload"]["values"][1] += .02
    elif defect == "swapped":
        native["consolidated_edge_nodes"][2]["endpoint_records"].reverse()
    elif defect in ("point", "support"):
        row = native["entity_records"][4 if defect == "point" else 2]
        raw = bytearray(part.read_bytes())
        off = row["byte_offset"] + row["definition_len"] + 13
        raw[off + row["value_len"] - 8] ^= 1
        # Even when CADIR agrees with the changed sketch, the CGM must still agree.
        row["value_payload"] = raw[off:off+row["value_len"]-6].hex()
        part.write_bytes(raw)
    else:
        part.write_bytes(part.read_bytes()[:-1])
    with pytest.raises(ValueError, match="Unproven native"):
        extract_planar_rectangles(model, part)


def test_external_scanner_link_requires_evidence_of_a_different_earlier_vertex():
    edge = _frame(0x5e, bytes.fromhex("0d030f090525"))
    gap = _frame(5, b"\x01", token=13)
    vertex = _frame(0x5d, b"\x07\x00")
    data = edge + gap + vertex
    assert _foreign_target(data, 100, 100, 1, len(data)) == 100+len(edge+gap)
    for invalid, limit in ((data, len(edge+gap)), (edge+gap+gap, len(data)), (edge+vertex, len(data))):
        with pytest.raises(ValueError):
            _foreign_target(invalid, 100, 100, 1, limit)
