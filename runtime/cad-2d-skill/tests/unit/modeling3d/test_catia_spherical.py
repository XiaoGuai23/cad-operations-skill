"""Synthetic CATIA records, no external reader or reference geometry required."""

from copy import deepcopy
import math
import struct

import pytest

from cad_skill_core.modeling3d.catia_spherical import recover_spherical_seams


def _xyz(x, y, z):
    return {"x": x, "y": y, "z": z}


def _patches():
    center, normal, ref = _xyz(0, 0, 0), _xyz(0, 1, 0), _xyz(1, 0, 0)
    sphere = {"kind": "sphere", "center": center, "radius": 5.0}
    rim = {"kind": "circle", "center": center, "radius": 5.0, "axis": normal, "ref_direction": ref}
    plane = {"kind": "plane", "origin": center, "normal": normal}
    unknown = {"kind": "unknown", "record": "catia:payload:unknown#brep-stream"}

    def record(key, data, token):
        return {"id": key, "geometry": {"kind": "solved", "value": deepcopy(data)},
                "source_object": {"format": "catia", "object_id": token, "instance_path": []}}

    def use(key, loop, edge, mate, reverse=False):
        return {"id": key, "owner_loop": loop, "edge": edge, "radial_next": mate,
                "sense": "reversed" if reverse else "forward", "pcurves": []}

    def edge(key, start, end, low=None):
        carrier = {"curve": key + "c"}
        if low is not None:
            carrier["param_range"] = [low, low + math.pi]
        return {"id": key, "carrier": carrier, "ends": {"start": start, "end": end}}

    geometry = {
        "bodies": [{"id": "body", "kind": "solid"}], "procedural_curves": [],
        "surfaces": [record("s1", sphere, "cgm-carrier:000051"), record("s2", sphere, "cgm-carrier:000052"),
                     record("s3", plane, "cgm-carrier:000053")],
        "faces": [{"id": "f" + n, "surface": "s" + n, "sense": "reversed",
                   "loops": {"kind": "classified", "outer": "l" + n, "inner": []}} for n in "12"]
                 + [{"id": "f3", "surface": "s3", "sense": "forward", "loops": {"inner": ["l3"]}}],
        "loops": [{"id": "l" + n, "face": "f" + n, "boundary": {"kind": "ring", "coedges": uses}}
                  for n, uses in zip("123", (["a", "b"], ["c", "d"], ["e", "f"]))],
        "coedges": [use("a", "l1", "rim1", "e"), use("b", "l1", "seam", "d", True),
                    use("c", "l2", "rim2", "f"), use("d", "l2", "seam", "b"),
                    use("e", "l3", "rim1", "a", True), use("f", "l3", "rim2", "c", True)],
        "edges": [edge("seam", "S", "N"), edge("rim1", "S", "N", math.pi / 2),
                  edge("rim2", "N", "S", 3 * math.pi / 2)],
        "curves": [record("seamc", unknown, "cgm-edge-support:000050"),
                   record("rim1c", rim, "r1"), record("rim2c", rim, "r2")],
        "vertices": [{"id": n, "point": n + "p"} for n in "SN"],
        "points": [{"id": "Sp", "position": _xyz(0, 0, -5)}, {"id": "Np", "position": _xyz(0, 0, 5)}],
    }

    def carrier(i, kind):
        return struct.pack("<I", i) + b"\x12\0\x33" + kind + struct.pack(">4f", 0, 0, 0, 5)

    storage = (b"FINJPL  \x00\x00\x00\x8e" + carrier(80, b"\x37")
               + carrier(81, b"\x35") + struct.pack("<6f", -0.5, -2.5, 0, 4.5, 2.5, 5)
               + carrier(82, b"\x35") + struct.pack("<6f", 2.5, -1.5, 0, 2.5, 1.5, 5))
    names = ("MRGEPoint", "RGEBlocMath", "LocalAxis", "TTRSLocalAxis")
    footer = b"\x81\x81\x81\x81\x06"
    data = (struct.pack("<BIBI", 50, 1, 50, 2) + b"\x82\x82\x87" + b"\xe8" * 6 + footer
            + struct.pack("<BIBI", 50, 3, 50, 4) + b"\x82\x82\x8a"
            + b"".join(b"\xe6" + struct.pack("<d", x) for x in (4, -3, 0, -0.6, -0.8, 0, 0.8, -0.6, 0)) + footer)
    native = {
        "finjpl_segments": [{"family": "storage", "type_word": 142, "data": storage.hex()}],
        "catalog_entries": [{"parent": "catalog", "ordinal": i, "value": name} for i, name in enumerate(names)],
        "object_graphs": [{"id": "graph", "catalog": "catalog"}],
        "entity_records": [{"lead": 3, "object_graph": "graph", "inline_body": data.hex()}],
    }
    return {"units": {"length": "millimeter"}, "geometry": geometry, "native": {"catia": native}}


def test_seam_matches_stored_circle_axis_and_leaves_both_patches_untouched():
    model = _patches()
    expected = deepcopy(model)
    geometry = expected["geometry"]
    geometry["curves"][0]["geometry"]["value"] = {
        "kind": "circle", "center": _xyz(0, 0, 0), "radius": 5.0,
        "axis": _xyz(-0.6, -0.8, 0.0), "ref_direction": _xyz(0, 0, -1),
    }
    geometry["edges"][0]["carrier"]["param_range"] = [0.0, math.pi]
    evidence = recover_spherical_seams(model)
    assert evidence["resolved_carriers"] == 1 and evidence["verified_face_boxes"] == 2
    assert model == expected
    assert recover_spherical_seams(model) is None
    assert model == expected


@pytest.mark.parametrize("fault", [
    "no_frame", "duplicate_frame", "unbound_fields", "wrong_axis", "wrong_box", "no_support",
    "non_antipodal", "same_side", "wrong_arc", "unequal_spheres", "other_ring", "pcurve", "unsafe_units",
])
def test_ambiguous_or_conflicting_records_fail_without_mutation(fault):
    model = _patches()
    native, geo = model["native"]["catia"], model["geometry"]
    if fault == "no_frame":
        native["entity_records"].clear()
    elif fault == "duplicate_frame":
        native["entity_records"] *= 2
    elif fault == "unbound_fields":
        native["catalog_entries"][0]["parent"] = "other"
    elif fault == "wrong_axis":
        record = native["entity_records"][0]
        record["inline_body"] = record["inline_body"].replace(struct.pack("<d", 0.8).hex(),
                                                               struct.pack("<d", 0.7).hex())
    elif fault == "wrong_box":
        segment = native["finjpl_segments"][0]
        segment["data"] = segment["data"].replace(struct.pack("<f", 4.5).hex(), struct.pack("<f", 4.4).hex())
    elif fault == "no_support":
        geo["curves"][0]["source_object"]["object_id"] = "cgm-edge-support:000099"
    elif fault == "non_antipodal":
        geo["points"][1]["position"]["z"] = 4.9
    elif fault == "same_side":
        geo["coedges"][1]["sense"] = "forward"
    elif fault == "wrong_arc":
        geo["edges"][2]["carrier"]["param_range"][1] += 0.1
    elif fault == "unequal_spheres":
        geo["surfaces"][0]["geometry"]["value"]["radius"] = 4.999
    elif fault == "other_ring":
        geo["loops"][2]["boundary"]["coedges"].append("g")
    elif fault == "pcurve":
        geo["coedges"][1]["pcurves"].append({"pcurve": "unrelated"})
    else:
        model["units"]["length"] = "inch"
    original = deepcopy(model)
    assert recover_spherical_seams(model) is None
    assert model == original
