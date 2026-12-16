"""Native constant-radius trims and the strict refusal gate, using synthetic data."""

from copy import deepcopy
import math
import struct
from types import SimpleNamespace

import numpy as np
import pytest

from cad_skill_core.modeling3d import catia_ball_trims as trims
from cad_skill_core.modeling3d import catia_recovery as recovery
from cad_skill_core.modeling3d import catia_offsets as offsets


def _point(x, y, z):
    return {"x": float(x), "y": float(y), "z": float(z)}


def _cylinder(radius):
    return {"kind": "cylinder", "origin": _point(0, 0, 0), "radius": radius,
            "axis": _point(0, 0, 1), "ref_direction": _point(1, 0, 0)}


def _jet():
    """Unit circle quadrant moving along Z, with two independent line contacts."""
    def station(x, y, z, angle):
        return {"first_limit": _point(x, y, z), "second_limit": _point(y, x, z),
                "center": _point(0, 0, z), "angle": angle}

    stations = []
    for z in (0., 1.):
        site = station(1., 0., z, math.pi / 2)
        site["first_derivative"] = station(0., 0., 1., 0.)
        site["second_derivative"] = station(0., 0., 0., 0.)
        stations.append({"knot": z, "multiplicity": 6, "site": site})
    wire = [0., 1.]
    for key in (None, "first_derivative", "second_derivative"):
        for item in stations:
            data = item["site"][key] if key else item["site"]
            for xyz in ("first_limit", "second_limit", "center"):
                wire.extend(data[xyz].values())
            wire.append(data["angle"])
    payload = bytes(4) + np.asarray(wire, dtype="<f8").tobytes()
    radius = int(np.array(1., dtype="<f8").view("<u8"))
    packet = {"site_count": 2, "scalar_jet": {"kind": "absent"}, "reference_scalar_bits": radius,
              "reference_scalar_repeat_bits": radius, "current_u_bits": [0, radius],
              "current_v_bits": [0, radius], "frame": {"byte_offset": 99, "payload": payload.hex()}}
    return {"kind": "rolling_ball_jet", "degree": 5, "stations": stations}, packet


@pytest.mark.parametrize("side", ["first", "last"])
def test_collapsed_tip_can_only_be_excluded_outside_both_contact_intervals(side):
    poles = np.ones((3, 6, 10))
    poles[0 if side == "first" else -1, 0 if side == "first" else -1, 9] = 0.
    knots = np.arange(4.)
    intervals = [(1., 2.), (1.4, 1.8)]
    jet = SimpleNamespace(poles=poles, knots=knots)
    trims._clip_inactive_tip(jet, intervals)
    keep = slice(1, None) if side == "first" else slice(None, -1)
    np.testing.assert_array_equal(jet.knots, knots[keep])
    np.testing.assert_array_equal(jet.poles, poles[keep])
    for which in (0, 1):
        bad = intervals.copy()
        bad[which] = (.999, 2.) if side == "first" else (1., 2.001)
        with pytest.raises(ValueError):
            trims._clip_inactive_tip(SimpleNamespace(poles=poles, knots=knots), bad)


@pytest.mark.parametrize("mode", ["missing-limit", "empty", "descending", "collapsed", "interior", "over-pi"])
def test_exclusion_does_not_hide_interior_or_degenerate_data(mode):
    jet = SimpleNamespace(knots=np.arange(2.), poles=np.ones((1, 6, 10)))
    intervals = [(0., 1.), (0., 1.)]
    if mode == "missing-limit":
        intervals.pop()
    if mode == "empty":
        intervals[0] = (.2, .2)
    if mode == "descending":
        intervals[0] = (.7, .5)
    if mode == "collapsed":
        jet.poles[0, 0, 9] = 0.
    if mode == "interior":
        jet.poles[0, 2, 9] = 1.e-4
    if mode == "over-pi":
        jet.poles[0, 2, 9] = math.pi
    with pytest.raises(ValueError):
        trims._clip_inactive_tip(jet, intervals)


def _edge(name, curve, start, end):
    return {"id": name, "carrier": {"curve": curve, "param_range": [0., 1.]},
            "ends": {"start": start, "end": end}}


def _section(support="cylinder", reverse=False):
    jet = trims.rb._Jet(*_jet())
    contacts = [_edge("contact-a", "a", "p", "s"), _edge("contact-b", "b", "q", "t")]
    ends = ("q", "p") if reverse else ("p", "q")
    edge = _edge("section", "arc", *ends)
    target = np.array([[1., 0., 0.], [0., 1., 0.]])
    if support == "cylinder":
        other = _cylinder(1.)
    else:
        other = {"kind": "torus", "axis": _point(1, 0, 0), "ref_direction": _point(0, 0, 1),
                 "center": _point(0, -3, 0), "major_radius": 3., "minor_radius": 1.}
    return jet, contacts, edge, target[::-1] if reverse else target, other


@pytest.mark.parametrize("support", ["cylinder", "torus"])
@pytest.mark.parametrize("reverse", [False, True])
def test_transverse_section_uses_the_unique_station_and_edge_direction(support, reverse):
    jet, contacts, edge, points, other = _section(support, reverse)
    curve, angle, gap = trims._transverse(jet, contacts, edge, points, other)
    assert curve["kind"] == "circle" and curve["radius"] == 1.
    assert curve["center"] == _point(0, 0, 0) and angle == math.pi / 2 and gap == 0.
    assert curve["axis"] == _point(0, 0, -1 if reverse else 1)
    assert curve["ref_direction"] == _point(*points[0])


@pytest.mark.parametrize("mode", ["absent", "duplicate", "split", "off-knot", "wrong-endpoint", "radius",
                                  "cylinder-origin", "cylinder-axis", "torus-center", "torus-axis",
                                  "torus-minor", "no-carrier", "jet-radius", "angle"])
def test_invalid_transverse_station_or_secondary_support_is_rejected(mode):
    support = "torus" if mode.startswith("torus") else "cylinder"
    jet, contacts, edge, points, other = _section(support)
    if mode == "absent":
        contacts.pop()
    if mode == "duplicate":
        contacts.append(deepcopy(contacts[0]))
    if mode == "split":
        edge["ends"]["end"] = "t"
    if mode == "off-knot":
        contacts[0]["carrier"]["param_range"][0] = .001
    if mode == "wrong-endpoint":
        points[0, 2] += .0001
    if mode == "radius":
        other["radius"] += .001
    if mode == "cylinder-origin":
        other["origin"]["y"] += .001
    if mode == "cylinder-axis":
        other.update(axis=_point(0, 1, 0))
    if mode == "torus-center":
        other["center"]["y"] += .001
    if mode == "torus-axis":
        other.update(axis=_point(0, 0, 1), ref_direction=_point(1, 0, 0))
    if mode == "torus-minor":
        other["minor_radius"] -= .001
    if mode == "no-carrier":
        other["kind"] = "sphere"
    if mode == "jet-radius":
        jet.radius += .1
    if mode == "angle":
        jet.poles[0, 0, 9] = 1.
    with pytest.raises(ValueError):
        trims._transverse(jet, contacts, edge, points, other)


def _pair(reverse=False):
    """A cylinder intersects a torus at constant minor angle pi/3.

    The common offset is 0.25 mm. The two native UV charts use different
    arc-length scales and a nonuniform knot vector.
    """
    major, minor, offset, phi = 3., .5, .25, math.pi / 3
    radius, z = major + minor * math.cos(phi), minor * math.sin(phi)
    cylinder = _cylinder(radius)
    torus = {"kind": "torus", "center": _point(0, 0, 0), "axis": _point(0, 0, 1),
             "major_radius": major, "minor_radius": minor, "ref_direction": _point(1, 0, 0)}
    original = {"major_radius": major, "minor_radius": minor + offset,
                "center": [0, 0, 0], "axis": [0, 0, 1], "direction_x": [1, 0, 0]}
    knots = [0., .3, 1.]

    def trace(name, u_scale, v):
        return {"id": name, "degree": 5, "family": "a", "extrapolation_sites": 0,
                "range": [0., 1.], "knots": knots.copy(),
                "points": [[u_scale * (.1 + .5 * t), v] for t in knots],
                "first_derivatives": [[u_scale * .5, 0.] for _ in knots],
                "second_derivatives": [[0., 0.] for _ in knots]}

    pair = [trace("cylinder-u", radius + offset, z), trace("torus-uv", major, (minor + offset) * phi)]
    target = np.array([[radius * math.cos(a), radius * math.sin(a), z] for a in (.1, .6)])
    return cylinder, torus, pair, [original], [_cylinder(radius + offset)], target[::-1] if reverse else target


@pytest.mark.parametrize("reverse", [False, True])
def test_offset_intersection_uses_both_original_radii_and_all_native_spans(reverse):
    args = _pair(reverse)
    curve, error, gap, witnesses = trims._offset_intersection(*args)
    assert witnesses == ["cylinder-u", "torus-uv"] and error < 2.e-7 and gap < 1.e-12
    assert curve["kind"] == "nurbs" and curve["degree"] == 10
    np.testing.assert_allclose(np.unique(curve["knots"]), [0., .7 if reverse else .3, 1.])
    poles = np.array([list(p.values()) for p in curve["poles"]["points"]])
    np.testing.assert_allclose(poles[[0, -1]], args[-1], atol=1.e-11, rtol=0)
    middle = trims.rb._basis(np.array([.5]), 10) @ poles[:11]
    angle = .1 + .5 * (.65 if reverse else .15)
    expected = [3.25 * math.cos(angle), 3.25 * math.sin(angle), .5 * math.sin(math.pi / 3)]
    np.testing.assert_allclose(middle[0], expected, atol=1.e-10, rtol=0)


@pytest.mark.parametrize("mode", [
    "axis", "major", "original-missing", "original-duplicate", "original-axis", "original-center",
    "cylinder-missing", "cylinder-axis", "offset-mismatch", "ambiguous-radius", "no-match", "duplicate",
    "mate-missing", "mate-duplicate", "mate-family", "mate-range", "mate-knots", "mate-degree",
    "mate-extrapolated", "mate-gap", "mate-derivative", "record-derivative", "record-missing-knot",
    "record-NaN", "repeated-knot", "range", "same-id",
])
def test_missing_ambiguous_or_inconsistent_offset_evidence_fails(mode):
    cylinder, torus, records, tori, originals, target = _pair()
    record, mate = records
    if mode == "axis":
        cylinder["axis"] = _point(0, 1, 0)
    if mode == "major":
        torus["major_radius"] = torus["minor_radius"]
    if mode == "original-missing":
        tori.clear()
    if mode == "original-duplicate":
        tori.append(deepcopy(tori[0]))
    if mode == "original-axis":
        tori[0]["axis"] = [0., 0., -1.]
    if mode == "original-center":
        tori[0]["center"][1] = .0001
    if mode == "cylinder-missing":
        originals.clear()
    if mode == "cylinder-axis":
        originals[0]["axis"] = _point(0, 1, 0)
    if mode == "offset-mismatch":
        originals[0]["radius"] += .0001
    if mode == "ambiguous-radius":
        originals.append(_cylinder(originals[0]["radius"] + .0000005))
    if mode == "no-match":
        target[1, 0] += .002
    if mode == "duplicate":
        records.append(dict(record, id="alternative"))
    if mode == "mate-missing":
        records.pop()
    if mode == "mate-duplicate":
        records.append(dict(mate, id="alternative"))
    if mode == "mate-family":
        mate["family"] = "unsupported"
    if mode == "mate-range":
        mate["range"][-1] = .99
    if mode == "mate-knots":
        mate["knots"][1] = .31
    if mode == "mate-degree":
        mate["degree"] = 4
    if mode == "mate-extrapolated":
        mate["extrapolation_sites"] = 1
    if mode == "mate-gap":
        mate["points"][1][1] += .002
    if mode == "mate-derivative":
        mate["first_derivatives"][1][0] += .01
    if mode == "record-derivative":
        record["second_derivatives"][1][1] = .3
    if mode == "record-missing-knot":
        record["first_derivatives"].pop()
    if mode == "record-NaN":
        record["points"][1][0] = float("nan")
    if mode == "repeated-knot":
        record["knots"][1] = mate["knots"][1] = 0.
    if mode == "range":
        record["range"][0] = mate["range"][0] = .01
    if mode == "same-id":
        record["id"] = mate["id"]
    with pytest.raises(ValueError):
        trims._offset_intersection(cylinder, torus, records, tori, originals, target)


def _model():
    """Minimal boundary subgraph with two independent contacts and a UV pair."""
    definition, packet = _jet()
    cylinder, torus, records, tori, originals, target = _pair()
    surfaces = [
        ("unbound-jet", {"construction": "construction"}),
        ("bounded-jet", {"kind": "unknown"}),
        ("section-cylinder", _cylinder(1.)),
        ("offset-cylinder", cylinder),
        ("offset-torus", torus),
        ("unoffset-cylinder", originals[0]),
        ("plane", {"kind": "plane"}),
    ]
    curves = []
    boundaries = []
    for i in (0, 1):
        name = f"catia:standard:curve#{i}"
        value = {"kind": "nurbs", "degree": 5, "periodic": False, "knots": [0.] * 6 + [1.] * 6,
                 "poles": {"kind": "polynomial", "points": [_point(1 - i, i, z) for z in (0., .2, .4, .6, .8, 1.)]}}
        for key in (f"catia:rolling-ball:limit#99:{i}", name):
            curves.append({"id": key, "geometry": {"kind": "solved", "value": deepcopy(value)}})
        boundaries.append(_edge(f"contact-{i}", name, ("p", "q")[i], ("s", "t")[i]))
    boundaries.extend([_edge("section", "arc", "p", "q"), _edge("ring", "intersection", "o", "w"),
                       _edge("plane-split", "pending", "s", "t")])
    for name in ("arc", "intersection", "pending"):
        curves.append({"id": name, "geometry": {"kind": "solved", "value": {"kind": "unknown"}}})
    sides = {"contact-0": ["bounded-jet"], "contact-1": ["bounded-jet"],
             "section": ["section-cylinder", "bounded-jet"], "ring": ["offset-cylinder", "offset-torus"],
             "plane-split": ["bounded-jet", "plane"]}
    points = {"p": [1, 0, 0], "q": [0, 1, 0], "s": [1, 0, 1], "t": [0, 1, 1], "o": target[0], "w": target[1]}
    loops = sorted({x for ids in sides.values() for x in ids})
    return {"geometry": {
        "surfaces": [{"id": k, "geometry": {"kind": "procedural" if k == "unbound-jet" else "solved",
                                            "value": v}} for k, v in surfaces],
        "curves": curves, "edges": boundaries,
        "faces": [{"id": "f-" + k, "surface": k, "loops": {"kind": "classified", "inner": []}} for k in loops],
        "loops": [{"id": k, "face": "f-" + k} for k in loops],
        "coedges": [{"edge": name, "owner_loop": k} for name, ids in sides.items() for k in ids],
        "vertices": [{"id": k, "point": k} for k in points],
        "points": [{"id": k, "position": _point(*p)} for k, p in points.items()],
        "procedural_surfaces": [{"id": "construction", "surface": "unbound-jet", "definition": definition}],
        "procedural_curves": [
            {"curve": item["carrier"]["curve"], "definition": {"kind": "intersection", "context": {
                "parameter_range": [0., 1.], "sides": [{"surface": s} for s in sides[item["id"]]]}}}
            for item in boundaries[2:]
        ],
    }, "native": {"catia": {
        "consolidated_rolling_ball_continuations": [packet], "consolidated_pcurves": records,
        "consolidated_tori": tori, "unknowns": [{"links": ["unbound-jet", "keep-this"]}],
    }}}


def test_binding_preserves_all_edges_and_defers_plane_trim_to_separate_proof():
    model = _model()
    geo = model["geometry"]
    saved = deepcopy(geo)
    report = trims.bind_ball_trims(model)
    assert report["mapped_faces"] == ["f-bounded-jet"] and report["rebound_procedural_surfaces"] == 1
    assert report["mapped_edges"] == ["section", "ring"] and report["transverse_arcs"] == ["section"]
    assert report["paired_native_trims"] == ["cylinder-u", "torus-uv"]
    assert report["paired_by_edge"] == {"ring": ["cylinder-u", "torus-uv"]}
    assert report["fit_max_error_mm"] < 2.e-7 and report["max_support_or_endpoint_gap_mm"] < 2.e-5
    for name in ("points", "vertices", "faces", "coedges", "loops"):
        assert geo[name] == saved[name]
    assert [e["id"] for e in saved["edges"]] == [e["id"] for e in geo["edges"]]
    assert geo["edges"][2]["carrier"]["param_range"] == [0., math.pi / 2]
    assert geo["procedural_curves"][0]["definition"]["context"]["parameter_range"] == [0., math.pi / 2]
    assert geo["procedural_surfaces"][0]["surface"] == "bounded-jet"
    assert "unbound-jet" not in {s["id"] for s in geo["surfaces"]}
    assert model["native"]["catia"]["unknowns"] == [{"links": ["keep-this"]}]
    values = {v["id"]: v["geometry"]["value"] for v in geo["curves"]}
    assert values["pending"] == {"kind": "unknown"}
    assert values["arc"]["kind"] == "circle" and values["intersection"]["kind"] == "nurbs"


@pytest.mark.parametrize("mode", ["packet", "packet-u", "construction", "missing-contact", "ambiguous-face",
                                  "extra-loop", "wrong-side", "wrong-range", "reused-pair", "bound-face",
                                  "lost-link", "duplicate-link", "no-cross-section", "no-pair"])
def test_binding_rejects_ambiguous_or_missing_evidence(mode):
    model = _model()
    geo, native = model["geometry"], model["native"]["catia"]
    if mode == "packet":
        native["consolidated_rolling_ball_continuations"].clear()
    if mode == "packet-u":
        native["consolidated_rolling_ball_continuations"][0]["current_u_bits"][1] = 1
    if mode == "construction":
        geo["surfaces"][0]["geometry"]["value"]["construction"] = "different"
    if mode == "missing-contact":
        geo["coedges"].pop(0)
    if mode == "ambiguous-face":
        geo["coedges"].extend({"edge": "contact-" + str(i), "owner_loop": "plane"} for i in (0, 1))
    if mode == "extra-loop":
        next(f for f in geo["faces"] if f["surface"] == "bounded-jet")["loops"]["inner"] = ["inner-loop"]
    if mode == "wrong-side":
        geo["procedural_curves"][0]["definition"]["context"]["sides"][0]["surface"] = "plane"
    if mode == "wrong-range":
        geo["procedural_curves"][1]["definition"]["context"]["parameter_range"] = [1., 2.]
    if mode == "reused-pair":
        geo["edges"].append(_edge("second-ring", "copy", "o", "w"))
        geo["curves"].append({"id": "copy", "geometry": {"kind": "solved", "value": {"kind": "unknown"}}})
        geo["coedges"].extend({"edge": "second-ring", "owner_loop": k} for k in ("offset-cylinder", "offset-torus"))
        geo["procedural_curves"].append(dict(geo["procedural_curves"][1], curve="copy"))
    if mode == "bound-face":
        geo["surfaces"][1]["geometry"]["value"]["kind"] = "plane"
    if mode == "lost-link":
        native["unknowns"][0]["links"].remove("unbound-jet")
    if mode == "duplicate-link":
        native["unknowns"][0]["links"].append("unbound-jet")
    if mode == "no-cross-section":
        next(c for c in geo["curves"] if c["id"] == "arc")["geometry"]["value"] = {"kind": "circle"}
    if mode == "no-pair":
        next(c for c in geo["curves"] if c["id"] == "intersection")["geometry"]["value"] = {"kind": "nurbs"}
    with pytest.raises(ValueError):
        trims.bind_ball_trims(model)


def _linked_pair():
    cgm = object.__new__(offsets._CGM)
    cgm.edges = {"e": (100, 105, 106, 107, 108)}
    cgm.uses = {100: ["e"]}
    cgm.face_keys = {"face-a": (10, 90, 11), "face-b": (20, 91, 21)}
    topo = SimpleNamespace(sides={"e": [({"surface": "face-a", "kind": "cylinder"}, {}),
                                         ({"surface": "face-b", "kind": "torus"}, {})]},
                           surface=lambda face: face)
    report = {"mapped_edges": ["section", "e"], "transverse_arcs": ["section"],
              "paired_by_edge": {"e": ["cylinder-u", "torus-uv"]},
              "paired_native_trims": ["cylinder-u", "torus-uv"]}
    domain = b"\x82\x09\x05\x0a\x85\x0d" + struct.pack("<9d", 0., 1., 1.e-6, 0., 1., 1., 0., 1., 1.e-6)
    cgm.records = {90: (90, 0x30, b""), 91: (91, 0x30, b""), 100: (100, 0x23, domain)}
    cgm.pcurves = {}
    for tag, record in enumerate(_pair()[2], 98):
        record.update(support_id=8, tail="0700")
        cgm.pcurves[tag] = record
        data = b"\x21\x15\x0d\x0c" + struct.pack("<3d", *record["knots"]) + b"\x0d\x01"
        data += np.asarray(record["points"], dtype="<f8").T.tobytes()
        data += np.asarray(record["first_derivatives"], dtype="<f8").T.tobytes()
        data += b"\x01" + np.asarray(record["second_derivatives"], dtype="<f8").T.tobytes()
        data += struct.pack("<2d", *record["range"]) + b"\x07\x00"
        cgm.records[tag] = (tag, 0x20, data)
    for tag, marker in [(107, struct.pack("<BdBB", 0x82, 0., 5, 1)), (108, struct.pack("<BdBB", 0x81, .7, 9, 2))]:
        owners = b"\x84" + bytes((tag - owner) * 4 + 1 for owner in (100, 100, 98, 99))
        cgm.records[tag] = (tag, 6, owners + marker)
    return cgm, topo, report


def test_native_pair_must_identify_its_two_charts_and_full_last_span():
    cgm, topo, report = _linked_pair()
    offsets._verify_rolling_pairs(cgm, topo, report)


@pytest.mark.parametrize("mode", ["swap", "borrow", "alias", "wrong-id", "changed-point", "wrong-chart",
                                  "trimmed", "span-number", "wrong-domain", "duplicate-use", "missing-edge"])
def test_reject_wrong_native_pair_even_when_endpoint_positions_match(mode):
    cgm, topo, report = _linked_pair()
    if mode == "swap":
        report["paired_by_edge"]["e"].reverse()
    if mode == "borrow":
        report["paired_by_edge"]["e"][0] = "unrelated-cylinder"
    if mode == "alias":
        cgm.pcurves[22] = deepcopy(cgm.pcurves[98])
    if mode == "wrong-id":
        report["paired_native_trims"].append("extra")
    if mode == "changed-point":
        cgm.pcurves[99]["points"][1][0] += 1.e-10
    if mode == "wrong-chart":
        cgm.pcurves[98]["support_id"] += 1
    if mode == "trimmed":
        cgm.records[108] = (108, 6, cgm.records[108][2][:-10] + struct.pack("<dBB", .6, 9, 2))
    if mode == "span-number":
        cgm.records[108] = (108, 6, cgm.records[108][2][:-2] + b"\x05\x02")
    if mode == "wrong-domain":
        cgm.records[100] = (100, 0x23, cgm.records[100][2][:-8] + struct.pack("<d", 2.e-5))
    if mode == "duplicate-use":
        cgm.uses[100].append("second")
    if mode == "missing-edge":
        report["paired_by_edge"].clear()
    with pytest.raises(ValueError):
        offsets._verify_rolling_pairs(cgm, topo, report)


def _loss(namespace, code, message):
    return {"severity": "error", "message": message,
            "code": {"kind": "namespaced", "value": {
                "namespace": namespace, "code": code, "kind": "topology_not_transferred"}}}


def _report(ids=("catia:standard:edge#0", "catia:standard:edge#12")):
    rule = "geometry_consistency.edge-curve-endpoints-miss-edge-vertex"
    message = "edge curve endpoints miss the edge's vertex positions by 0.012345"
    findings = [{"check": "geometric_consistency", "rule": rule, "severity": "error",
                 "message": message, "entity": key, "related": []} for key in ids]
    loss = [_loss("export", "record.invalid", f"{key}: {message} ({rule})") for key in ids]
    refusal = "the write's strictness refuses export:record.invalid: " + (loss[0]["message"] if loss else "")
    return {"command": "convert", "generator": recovery._READER, "ir_version": "11", "status": "refused",
            "check_report": {"findings": findings + [{"severity": "warning"}, {"severity": "info"}]},
            "refusal": {"stage": "export", "code": "strict_export_rejected", "message": refusal},
            "export": {"identity": {"kind": "native", "target": "step:ap214"},
                       "losses": loss + [_loss("step", "topology.face-no-writable-bounds", "missing trim"),
                                         {"severity": "warning"}, {"severity": "info"}]}}


def test_refusal_requires_a_one_to_one_match_independent_of_loss_order():
    report = _report()
    report["export"]["losses"].reverse()
    assert recovery._verified_endpoint_refusal(report) == ["catia:standard:edge#0", "catia:standard:edge#12"]


@pytest.mark.parametrize("ids", [
    (), ("catia:standard:edge#0",) * 2, ("catia:standard:edge#",), ("catia:standard:edge#01",),
    ("catia:standard:edge#-1",), ("catia:standard:edge#1x",), ("catia:standard:face#1",),
    tuple(f"catia:standard:edge#{k}" for k in range(65)),
])
def test_refusal_rejects_malformed_excess_or_duplicate_edges_even_when_messages_agree(ids):
    with pytest.raises(ValueError):
        recovery._verified_endpoint_refusal(_report(ids))


@pytest.mark.parametrize("mode", [
    "command", "version", "reader", "success", "output", "stage", "code", "reason", "target",
    "wrong-kind", "check", "rule", "related", "severity", "loss-severity", "loss-kind", "category",
    "namespace", "extra", "missing", "duplicate", "changed-message", "other-omission",
])
def test_refusal_rejects_unrelated_or_unmatched_diagnostics(mode):
    report = _report()
    export = report["export"]
    findings, losses = report["check_report"]["findings"], export["losses"]
    if mode == "command":
        report["command"] = "dump"
    if mode == "version":
        report["ir_version"] = "10"
    if mode == "reader":
        report["generator"] += "-modified"
    if mode == "success":
        report["status"] = "ok"
    if mode == "output":
        report["written_outputs"] = [{"path": "partial.step"}]
    if mode == "stage":
        report["refusal"]["stage"] = "decode"
    if mode == "code":
        report["refusal"]["code"] = "invalid"
    if mode == "reason":
        report["refusal"]["message"] += " changed"
    if mode == "target":
        export["identity"]["target"] = "step:ap242"
    if mode == "wrong-kind":
        export["identity"]["kind"] = "mesh"
    if mode == "check":
        findings[0]["check"] = "topology"
    if mode == "rule":
        findings[0]["rule"] += "-other"
    if mode == "related":
        findings[0]["related"].append("other")
    if mode == "severity":
        findings[1]["severity"] = "blocking"
    if mode == "loss-severity":
        losses[0]["severity"] = "blocking"
    if mode == "loss-kind":
        losses[0]["code"]["kind"] = "other"
    if mode == "category":
        losses[0]["code"]["value"]["kind"] = "geometry_not_transferred"
    if mode == "namespace":
        losses[0]["code"]["value"]["namespace"] = "step"
    if mode == "extra":
        losses.append(_loss("export", "record.invalid", "other error"))
    if mode == "missing":
        losses.pop(1)
    if mode == "duplicate":
        losses[1] = deepcopy(losses[0])
    if mode == "changed-message":
        losses[1]["message"] += " changed"
    if mode == "other-omission":
        losses.append(_loss("step", "topology.unrecognised", "unrecognised"))
    with pytest.raises(ValueError):
        recovery._verified_endpoint_refusal(report)
