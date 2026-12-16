"""Independent compact CADIR fixtures for sketch-to-Fill provenance."""

import copy
import json
import math
import struct

import pytest

from cad_skill_core.modeling3d.catia_fill_sketch import extract_planar_triangles, has_sketch_boundary


def _fixture(*, grouped=False, fault=None):
    # Use a different plane, dimensions, graph ids and catalog order from the
    # CADIR corpus. Encode the FINJPL records independently of the reader.
    data = bytearray(b"native")
    entities, objects, catalog = [], [], []
    names = ("PRTSketch", "2DLine", "2DPoint", "SketchSupport", "StartPoint", "EndPoint", "SolveManager",
             "GSMFill", "Boundary", "OutputManager", "2DCircle", "ConstraintDYS",
             "R7ProjectedGeometrySet", "R7Imported3DGeometry", "ImportedGeometry")
    for ordinal, name in enumerate(names, start=300):
        catalog.append(dict(id="entry/" + name, parent="catalog", ordinal=ordinal, value=name,
                            byte_offset=len(data)))
        data.extend(bytes([len(name) + 1]) + name.encode("ascii"))

    def selector(name):
        return dict(name=name, ordinal=names.index(name) + 300, entry="entry/" + name)

    def ref(name):
        return selector(name)["ordinal"] + 1

    def wide(n):
        return struct.pack("<BI", 0x32, n)

    def atom(n):
        return bytes([0xD2, n - 257])

    def packet(kind, value):
        return struct.pack("<BBI", 0x7C, kind, len(value) + 6) + value

    def add(eid, name, *, owner=271, fields=None, payload=b"\xfe", value=b"", selections=(), late=False):
        cls = dict(selector(name), token={"Wide": ref(name)})
        definition = b"\x00\x08" + wide(ref(name)) * 2 + struct.pack("<BI", 0xEA, eid)
        raw = packet(5, b"\x00" + packet(6, definition) + packet(7, value))
        entity = dict(entity_id=eid, ordinal=len(entities), id=f"e{eid}", object_record=f"o{eid}",
                      compact_class=cls, object_graph="graph", byte_offset=len(data), byte_len=len(raw),
                      definition_len=len(definition) + 6, value_len=len(value) + 6, value_payload=value.hex(),
                      record_suffix="", value_schema_selections=list(selections))
        if name == "GSMFill":
            entity["definition_schema_selections"] = [dict(selector("Boundary"), offset=n) for n in (2, 7)]
        data.extend(raw)
        entities.append(entity)
        lead = 84 if late else 20
        count = 2 if late else 1
        head = [{"Lead": lead}, "Separator", {"Reference": 4}] + [{"Reference": owner}] * count
        obj = packet(9, bytes([lead, 1, 132]) + atom(owner) * count + packet(10, payload))
        objects.append(dict(id=f"o{eid}", entity_record=entity["id"], parent="graph", entity_id=eid,
                            ordinal=entity["ordinal"], lead=lead, head=head, class_ref=owner,
                            payload=dict(fields=fields or ["Terminator"], size=len(payload)),
                            byte_offset=len(data), byte_len=len(obj)))
        data.extend(obj)

    def vector(items):
        return b"".join(struct.pack("<Bd", 0xE6, x) for x in items)

    members = [271, *range(280, 286), *range(290, 296)]
    output = fault in ("projection", "orphan_projection", "no_output_marker")
    if output:
        members.extend([272, 296, 297])
    if fault == "missing_child":
        members.remove(295)
    if fault == "unknown_child":
        members.append(296)
    count = len(members) + 1
    entries = [{"Reference": {"offset": 2 + i * 3, "value": k + 1}} for i, k in enumerate(members)]
    entries.append({"Reference": {"offset": 2 + len(members) * 3, "value": ref("SolveManager")}})
    payload = bytes([0x3B if grouped else 0x3D, 128 + count]) + b"".join(b"\x81" + atom(e + 1) for e in members)
    payload += b"\x81" + wide(ref("SolveManager")) + b"\xfe"
    if grouped:
        fields = [{"List": {"offset": 0, "declared_count": count, "items": entries}}]
    else:
        fields = [{"Atom": {"offset": 0, "value": 0x3D}}, {"Atom": {"offset": 1, "value": count}}, *entries]
    add(270, "PRTSketch", owner=261, fields=fields + ["Terminator"], payload=payload)
    axes = bytes.fromhex("e7e8e8e8e7e8") if fault != "skew" else bytes.fromhex("e7e8e8e7e8e8")
    support = bytes.fromhex("e8e007378a81") + axes + vector((3, -2, 5)) + b"\xfe"
    add(271, "SketchSupport", value=support * (2 if fault == "duplicate_support" else 1))
    if output:
        target = 275 if fault == "orphan_projection" else 274
        fields = [{"Atom": {"offset": 0, "value": 61}}, {"Atom": {"offset": 1, "value": 2}},
                  {"Reference": {"offset": 2, "value": target}},
                  {"Reference": {"offset": 5, "value": ref("ImportedGeometry")}}, "Terminator"]
        payload = b"\x3d\x82\x81" + atom(target) + b"\x81" + wide(ref("ImportedGeometry")) + b"\xfe"
        add(272, "R7ProjectedGeometrySet", fields=fields, payload=payload)
        add(273, "R7Imported3DGeometry", owner=273)
    points = [(0, 0), (4, 0), (0, 3), (8, 1), (8, 4), (12, 1)]
    if fault == "nested":
        points[3:] = [(1, 1), (1, 1.5), (1.5, 1)]
    if fault == "touching":
        points[3] = (4, 0)
    if fault == "collinear":
        points[2] = (0.5, 0)
    for i, pt in enumerate(points):
        if i == 0 and fault == "moved_point":
            pt = (0.01, 0)
        add(280 + i, "2DPoint", value=bytes.fromhex("e8e407378381") + vector(pt) + b"\xfe\xfe")

    pairs = [(0, 1), (2, 1), (2, 0), (3, 4), (4, 5), (5, 3)]
    if fault == "open":
        pairs[-1] = (5, 1)
    if fault == "duplicate_line":
        pairs[-1] = (5, 4)
    for i, (a, b) in enumerate(pairs):
        x, y = points[a]
        length = math.dist(points[a], points[b])
        dx, dy = (points[b][0] - x) / length, (points[b][1] - y) / length
        if i == 0:
            if fault == "moved_line":
                y += 0.01
            if fault == "bad_direction":
                dx *= 2
                length /= 2
            if fault == "nan":
                length = math.nan
            if fault == "tolerance":
                x += 1.01e-6
            if fault == "within":
                x += 0.95e-6
            if fault == "mislinked":
                a = 2
        fields = [{"Reference": {"offset": 0, "value": ref("StartPoint")}},
                  {"Atom": {"offset": 5, "value": a + 281}},
                  {"Reference": {"offset": 7, "value": ref("EndPoint")}},
                  {"Atom": {"offset": 12, "value": b + 281}}, "Terminator"]
        payload = wide(ref("StartPoint")) + atom(a + 281) + wide(ref("EndPoint")) + atom(b + 281) + b"\xfe"
        value = bytes.fromhex("e8e407378881") + vector((x, y, dx, dy, 0, length)) + b"\xe7\xfe"
        selections = []
        if i == 0 and fault == "false_output":
            value = wide(ref("OutputManager") - 1) + bytes.fromhex("82e8e00a37828102fe") + value
            selections.append(dict(selector("OutputManager"), offset=0))
        add(290 + i, "2DLine", fields=fields, payload=payload, value=value, selections=selections)
    if fault == "unknown_child":
        add(296, "2DCircle")
    fields = [{"Reference": {"offset": 0, "value": ref("Boundary")}}, {"Atom": {"offset": 5, "value": 2}},
              {"Reference": {"offset": 6, "value": 271}}, "Terminator"]
    add(300, "GSMFill", owner=261, fields=fields, payload=wide(ref("Boundary")) + b"\x82\x81" + atom(271) + b"\xfe")
    if output:
        fields = [{"Reference": {"offset": 0, "value": ref("StartPoint")}},
                  {"Atom": {"offset": 5, "value": 274}},
                  {"Reference": {"offset": 7, "value": ref("EndPoint")}},
                  {"Atom": {"offset": 12, "value": 298}}, "Terminator"]
        payload = wide(ref("StartPoint")) + atom(274) + wide(ref("EndPoint")) + atom(298) + b"\xfe"
        marker = wide(ref("OutputManager") - 1) + bytes.fromhex("82e8e00a37828102fe")
        value = bytes.fromhex("e8e407378881") + vector((0, 0, 1, 0, 0, 1)) + b"\xe7\xfe"
        selections = [dict(selector("OutputManager"), offset=0)] if fault != "no_output_marker" else []
        add(296, "2DLine", fields=fields, payload=payload, late=True,
            selections=selections, value=marker + value if selections else value)
        add(297, "2DPoint", late=True, value=bytes.fromhex("e8e407378381") + vector((1, 0)) + b"\xfe")
    native = dict(entity_records=entities, catalog_entries=catalog, object_graph_records=objects,
                  object_graphs=[dict(id="graph", catalog="catalog", finjpl_segment="seg", byte_offset=0,
                                      byte_len=len(data))],
                  finjpl_segments=[dict(id="seg", data=data.hex(), byte_offset=0, byte_len=len(data))])
    return {"units": {"length": "millimeter"}, "tolerances": {"linear": 1e-6},
            "geometry": {}, "native": {"catia": native}}


@pytest.mark.parametrize("grouped", [True, False])
def test_two_separate_ccw_triangles_and_numeric_evidence(grouped):
    model = _fixture(grouped=grouped, fault="within")
    before = copy.deepcopy(model)
    assert has_sketch_boundary(model)
    triangles = extract_planar_triangles(model)
    assert model == before and len(triangles) == 2
    json.dumps(triangles, allow_nan=False)
    a, b = triangles
    assert a["points"] == [(3., -2., 5.), (7., -2., 5.), (3., 1., 5.)]
    assert b["points"] == [(11., 2., 5.), (11., -1., 5.), (15., -1., 5.)]
    assert a["normal"] == b["normal"] == (0., 0., 1.)
    assert a["u_axis"] == (1., 0., 0.)
    assert a["evidence"]["point_entity_ids"] == [280, 281, 282]
    assert a["evidence"]["line_entity_ids"] == [290, 291, 292]
    assert a["evidence"]["max_endpoint_error_mm"] == pytest.approx(0.95e-6)


def test_projection_requires_an_explicit_imported_point_and_private_endpoint():
    triangles = extract_planar_triangles(_fixture(fault="projection"))
    assert len(triangles) == 2
    for profile in triangles:
        proof = profile["evidence"]
        excluded, = proof["excluded_output_lines"]
        assert excluded["line_entity_id"] == 296 and excluded["imported_geometry_entity_id"] == 273
        assert excluded["point_entity_id"] == 297 and 297 not in proof["point_entity_ids"]


@pytest.mark.parametrize("fault", [
    "moved_point", "moved_line", "bad_direction", "nan", "tolerance", "skew", "duplicate_support",
    "mislinked", "missing_child", "unknown_child", "false_output", "collinear", "nested", "touching",
    "open", "duplicate_line", "orphan_projection", "no_output_marker",
])
def test_native_inconsistency_rejected_even_when_bytes_and_decoded_rows_agree(fault):
    model = _fixture(fault=fault)
    assert has_sketch_boundary(model)
    with pytest.raises(ValueError):
        extract_planar_triangles(model)


@pytest.mark.parametrize("fault", [
    "duplicate", "catalog", "reference", "segment", "cross_graph", "stale_point", "wrong_owner",
    "stale_line", "stale_symbol", "missing_boundary", "stale_sheet",
])
def test_partial_or_stale_native_proof_cannot_pass(fault):
    model = _fixture()
    native = model["native"]["catia"]
    rows, objects = native["entity_records"], native["object_graph_records"]
    if fault == "duplicate":
        rows.append(dict(rows[2]))
    if fault == "catalog":
        native["catalog_entries"][2]["parent"] = "other"
    if fault == "reference":
        objects[8]["payload"]["fields"][3]["Atom"]["value"] += 1
    if fault == "segment":
        native["finjpl_segments"][0]["byte_offset"] += 1
    if fault == "cross_graph":
        rows[2]["object_graph"] = "other"
    if fault == "wrong_owner":
        objects[2]["head"][-1]["Reference"] += 1
    if fault in ("stale_point", "stale_line"):
        row = rows[2 if fault == "stale_point" else 8]
        row["value_payload"] = row["value_payload"].replace("0000000000000000", "000000000000f03f", 1)
    if fault == "stale_symbol":
        rows[2]["compact_class"]["ordinal"] += 1
    if fault == "missing_boundary":
        rows[-1]["definition_schema_selections"].pop()
    if fault == "stale_sheet":
        model["geometry"] = {"points": [{"id": "catia:outer-sheet:point#1:0:280"}]}
    with pytest.raises(ValueError):
        extract_planar_triangles(model)


def test_non_sketch_reference_cannot_be_inferred_from_unrelated_points():
    model = _fixture()
    native = model["native"]["catia"]
    native["object_graph_records"][-1]["payload"]["fields"][2]["Reference"]["value"] = 272
    assert not has_sketch_boundary(model)
    with pytest.raises(ValueError):
        extract_planar_triangles(model)
