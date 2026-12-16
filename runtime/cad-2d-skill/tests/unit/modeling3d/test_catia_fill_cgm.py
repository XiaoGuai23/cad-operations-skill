"""Synthetic CATIA Fill, Split, wire and shell records. No external files."""
from __future__ import annotations

import copy
import json
import math
from struct import pack

import pytest

from cad_skill_core.modeling3d.catia_fill_cgm import extract_planar_discs


def _fixture(tmp_path, split=False, fault=None):
    part = tmp_path / "fixture.CATPart"
    center = (6., -4., 3.)
    normal_axis = 1 if split else 2
    u, v, radius, angle = (6., 3. if split else 4., 7.25, .125)
    entities, meta = [], []
    labels = ["Boundary", "ToCut", "Cutting", "_FtrList"]
    native = {
        "entity_records": entities,
        "object_graph_records": meta,
        "object_graphs": [{"id": "g", "catalog": "c"}],
        "catalog_entries": [{"ordinal": i, "value": value, "parent": "c"} for i, value in enumerate(labels)],
        "consolidated_class61_records": [], "consolidated_class5b5c_records": [], "consolidated_circles": [],
    }
    model = {"units": {"length": "millimeter", "angle": "radian"}, "native": {"catia": native}}

    def entity(key, kind, fields):
        row = {"id": f"entity{key}", "entity_id": key, "compact_class": {"name": kind},
               "object_graph": "g", "object_record": f"meta{key}"}
        entities.append(row)
        meta.append({"id": row["object_record"], "entity_id": key, "entity_record": row["id"],
                     "parent": "g", "payload": {"fields": fields}})
        return row

    def field(i, value, kind="Reference"):
        return {kind: {"value": value, "offset": i}}

    entity(11, "GSMFill", [field(0, 1), field(5, 2, "Atom"), field(6, 12)])
    entity(12, "PRTSketch", [{"List": {"declared_count": 1, "items": [field(2, 13)]}}])
    circle = entity(13, "2DCircle", [])
    if split:
        entity(14, "FeatureREDGE", [])
        entity(15, "GSMSplit", [field(0, 2), field(5, 11, "Atom"), field(10, 0, "Atom"),
                               field(11, 2, "Atom"), field(12, 14), field(18, 3),
                               field(24, 2, "Atom"), field(25, 14)])

    payload = bytearray()
    items = []
    for value in (u, v, 0., radius, angle, angle, 1.):
        if value in (0., 1.):
            items.append({"UnitLiteral" if value else "ZeroLiteral": {"offset": len(payload)}})
            payload.extend(b"\xe7" if value else b"\xe8")
        else:
            bits = int.from_bytes(pack("<d", value), "little")
            items.append({"Binary64": {"bits": bits, "offset": len(payload)}})
            payload.extend(pack("<Bd", 0xe6, value))
    packet = {"Numeric": {"items": items, "layout_atom": 8, "type_selector": 2020, "value_atom": 1}}
    circle.update(byte_len=len(payload), byte_offset=0, value_payload=payload.hex(), value_packets=[packet],
                  value_schema_selections=[{"name": "Radius", "packets": [packet]}])

    def obj(i, owner, body):
        obj_data = b"\x54\x01\x80" + owner + b"|\x0a" + pack("<I", len(body) + 7) + body + b"\xfe"
        size = len(obj_data) + 6
        meta[i].update(byte_len=size, byte_offset=len(payload))
        payload.extend(b"|\x09" + pack("<I", size) + obj_data)

    parent = b"\x84\x83"
    obj(0, parent, pack("<BI3BI", 0x32, 1, 0x82, 0x81, 0x80, 12))
    obj(1, parent, b"\x37\x82\x81\x80" + pack("<I", 19 if fault == "sketch-ref" else 13) + b"\x81")
    obj(2, b"\x80" + pack("<I", 12), b"\x81")
    if split:
        ref = b"\x82\x81\x80" + pack("<I", 14)
        header = pack("<BIBIB", 0x32, 2, 0x80, 17 if fault == "split-ref" else 11, 0x92)
        obj(4, parent, header + ref + b"\x81\x32" + pack("<I", 3) + ref)
    base = len(payload)
    raw = bytearray(b"FINJPL  \x01\x01\x00\x01")
    native["consolidated_class60_records"] = [{"frame": {"byte_offset": base + len(raw)}}]
    raw.extend(b"\xb2\x03\x60\x01\x05\x00")
    start = len(raw)
    previous = -14

    def emit(index, kind, data):
        nonlocal previous
        token = 4 * (index - previous) + 1
        previous = index
        flag = 0x13 if kind == 0x5b else 3
        offset = len(raw) + base
        raw.extend(bytes((0xb2, flag, kind, len(data), token)) + data)
        info = {"byte_offset": offset, "flag": flag, "payload": data.hex(), "header_token": token, "width": 1}
        if kind == 0x5b:
            native["consolidated_class5b5c_records"].append({**info, "class": 0x5b, "id": f"box{index}"})
        if kind == 0x61:
            member = {"encoding": "backward_distance", "orientation_bit": False, "value": data[1] >> 2}
            native["consolidated_class61_records"].append(
                {"frame": info, "id": f"shell{index}", "zero_prefix": True, "roster_control": 3, "members": [member]})
        return info

    def links(key, *targets):
        data = bytearray([0x80 + len(targets)])
        for ref in targets:
            delta = key - ref
            if delta >= 64:
                data.extend((4, delta))
            else:
                data.append((4 * delta + 1) if delta > 0 else (-4 * delta - 1))
        return bytes(data)

    def bounds(key, target, pad):
        extents = [x + d * (pad if axis == normal_axis else pad + radius)
                   for axis, x in enumerate(center) for d in (-1, 1)]
        if fault == "position" and key == 33:
            extents[0] += .5
        emit(key, 0x5b, links(key, target) + b"\x05\x01" + pack("<6fB", *extents, 3))

    def half(key, r, side):
        lo = (side - 1) * math.pi * r
        hi = lo + math.pi * r
        if key == 18 and fault == "gap":
            lo += .1
            hi += .1
        shift = lo - math.pi * r / 2
        ref = key - 14 if fault != "chart" or key != 17 else 2
        x = .2 if fault == "eccentric" and key > 40 else 0.
        data = pack("<B5dBd", ref * 4 + 1, x, 0., r, lo, hi, 1, shift)
        info = emit(key, 0x19, data)
        native["consolidated_circles"].append({
            "byte_offset": info["byte_offset"], "frame_token": info["header_token"], "id": f"arc{key}",
            "record_id": ref, "layout": 50, "center_pair": [x, 0.], "radius": r,
            "range": [lo, hi], "full_circle": False, "chart_shift": shift})

    emit(-13, 0x19, pack("<B5dBd", 9, u, v, radius, angle * radius, (angle + math.tau) * radius, 1, angle * radius))
    bounds(-12, -11, .001)
    emit(-11, 0x5c, links(-11, -2, -1))
    emit(-10, 0x24, links(-10, -13) + b"\x0f\x87")
    for key in (-9, -8, -7):
        emit(key, 6, links(key, -10, -13))
    emit(-6, 5, links(-6, -9, -8 if fault == "seam" else -7))
    emit(-5, 5, links(-5, -8))
    emit(-4, 0x5d, b"\x09\0")
    emit(-3, 0x5d, b"\x09\0")
    emit(-2, 0x5e, links(-2, -10, -4, -3, -9, -8)[1:] + b"\1")
    emit(-1, 0x5e, links(-1, -10, -3, -4, -8, -7)[1:] + b"\1")
    for key in (8, 10):
        emit(key, 0x5d, b"\x3f\0")
    emit(12, 0x5e, links(12, 22, 8, 10, 25, 27)[1:] + b"\x22")
    emit(13, 0x5e, links(13, 23, 10, 8, 28, 29)[1:] + b"\x22")
    selector = b"\xb4\xe8" if split else b"\xd4\xe8"
    emit(14, 0x27, selector + pack("<7d", *center, -10, 10, -10, 10))
    half(17, radius, 0)
    half(18, radius, 1)
    emit(20, 0x5f, links(20, 14, 21) + b"\3")
    emit(21, 0x62, links(21, 17, 12, 18, 13, 14) + b"\x82\xc1\x1b\x01")
    for k in (22, 23):
        emit(k, 0x24, links(k, k - 5) + b"\x0f\x87")
    emit(24, 5, links(24, 25, 28 if fault == "join" else 29))
    emit(25, 6, links(25, 22, 17) + b"\x84")
    emit(26, 5, links(26, 27, 28))
    emit(27, 6, links(27, 22, 17) + b"\x88")
    emit(28, 6, links(28, 23, 18) + b"\x84")
    emit(29, 6, links(29, 23, 18) + b"\x88")
    emit(31, 0x61, links(31, 20) + b"\0\3\3")
    bounds(33, 31, .1)
    emit(34, 0x5b, links(34, 35) + b"\5\0\3")
    if split:
        emit(35, 0x5c, links(35, 12, 13))
        bounds(37, 84, .1)
        for i, k in enumerate((43, 57)):
            half(k, 3., i)
            emit(k + 1, 0x24, links(k + 1, k) + b"\x0f\x87")
            emit(k + 2, 6, links(k + 2, k + 1, k) + (b"\x84" if fault == "orientation" else b"\x88"))
            emit(k + 3, 6, links(k + 3, k + 1, k) + b"\x84")
            emit(k + 4, 0x5e, links(k + 4, k + 1, k + 5, 48 if i else 62, k + 2, k + 3)[1:] + b"\x21")
            emit(k + 5, 0x5d, b"\7\0")
            emit(k + 7, 5, links(k + 7, k + 2, 46 if i else 60))
        emit(80, 0x62, links(80, 43, 47, 57, 61, 14) + b"\x82\x50\x1b\x01")
        emit(83, 0x5f, links(83, 14, 21, 79 if fault == "split" else 80) + b"\3")
        emit(84, 0x61, links(84, 83) + b"\0\3\3")
    else:
        emit(35, 0x61, links(35, 2) + b"\0\3\3")
    if fault == "ambiguous":
        raw.extend(raw[start:])
    if fault == "truncated":
        raw = raw[:-1]
    native["finjpl_segments"] = [{"byte_offset": base, "byte_len": len(raw), "name": "CATProjectFlags",
                                  "data": raw.hex()}]
    part.write_bytes(payload + raw)
    return model, part


@pytest.mark.parametrize("split", (False, True))
def test_disc_or_terminal_annulus_only(tmp_path, split):
    model, part = _fixture(tmp_path, split)
    saved, original = copy.deepcopy(model), part.read_bytes()
    result, = extract_planar_discs(model, part)
    assert result["center"] == (6., -4., 3.)
    assert result["normal"] == ((0., -1., 0.) if split else (0., 0., 1.))
    assert result["u_axis"] == (1., 0., 0.)
    assert result["outer_radius"] == 7.25
    assert result["inner_radius"] == (3. if split else 0.)
    assert result["native_id"] == ("entity15" if split else "entity11")
    evidence = result["evidence"]
    assert evidence["visibility_verified"] is False
    assert evidence["outer_arc_ids"] == ["arc17", "arc18"]
    if split:
        assert evidence["inner_arc_ids"] == ["arc43", "arc57"]
        assert evidence["intermediate_fill_exported"] is False
    json.dumps(result, allow_nan=False)
    assert model == saved and part.read_bytes() == original


@pytest.mark.parametrize("fault", ["gap", "chart", "join", "position", "split", "orientation", "ambiguous",
                                   "eccentric", "truncated", "sketch-ref", "split-ref", "seam"])
def test_inconsistent_cgm_is_rejected_even_when_the_cadir_agrees(tmp_path, fault):
    model, part = _fixture(tmp_path, True, fault)
    with pytest.raises(ValueError, match="native evidence"):
        extract_planar_discs(model, part)


@pytest.mark.parametrize("fault", [
    "missing-arc", "duplicated-shell", "wrong-member", "wrong-radius", "not-closed",
    "wrong-sketch", "no-split", "not-cutting-fill", "detached-cutter", "nonfinite", "source", "units",
])
def test_missing_duplicate_or_conflicting_independent_proof(tmp_path, fault):
    model, part = _fixture(tmp_path, True)
    native = model["native"]["catia"]
    entities, meta = native["entity_records"], native["object_graph_records"]
    if fault == "missing-arc":
        native["consolidated_circles"].pop()
    elif fault == "duplicated-shell":
        shells = native["consolidated_class61_records"]
        shells.append(copy.deepcopy(shells[-1]))
    elif fault == "wrong-member":
        native["consolidated_class61_records"][-1]["members"][0]["value"] += 1
    elif fault == "wrong-radius":
        native["consolidated_circles"][0]["radius"] += .5
    elif fault == "not-closed":
        native["consolidated_circles"][1]["range"][1] -= .1
    elif fault == "wrong-sketch":
        meta[0]["payload"]["fields"][2]["Reference"]["value"] = 13
    elif fault == "no-split":
        entities.pop()
        meta.pop()
    elif fault == "not-cutting-fill":
        meta[-1]["payload"]["fields"][1]["Atom"]["value"] = 12
    elif fault == "detached-cutter":
        meta[-1]["payload"]["fields"][7]["Reference"]["value"] = 13
    elif fault == "nonfinite":
        entities[2]["value_packets"][0]["Numeric"]["items"][0]["Binary64"]["bits"] = 0x7ff8000000000000
    elif fault == "source":
        part.write_bytes(part.read_bytes()[:-1])
    elif fault == "units":
        model["units"]["length"] = "meter"
    with pytest.raises(ValueError, match="native evidence"):
        extract_planar_discs(model, part)
