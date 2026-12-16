"""Small synthetic A5 frames. No vendor files or native executable needed."""

from copy import deepcopy
import struct
from types import SimpleNamespace

import numpy as np
import pytest

from cad_skill_core.modeling3d import catia_ruled as ruled


def _frame(offset=0):
    return {
        "id": f"catia:freeform:surf#{offset}",
        "source_object": {"format": "catia", "instance_path": [],
                          "object_id": f"cgm-a5-surface-frame:{offset:010d}"},
        "geometry": {"kind": "solved", "value": {
            "kind": "nurbs", "normal_reversed": False, "u_periodic": False, "v_periodic": False,
            "u_degree": 5, "v_degree": 1, "u_knots": [0.] * 6 + [2.] * 6, "v_knots": [0., 0., 1., 1.],
            "poles": {"kind": "polynomial", "rows": [
                [{"x": float(x), "y": float(y+offset), "z": float(x*(5-x))} for y in (0, 1)]
                for x in range(6)
            ]},
        }},
    }


def _chart(offset=0):
    row = _frame(offset)
    return ruled._patch(row), row["geometry"]["value"]


@pytest.mark.parametrize("field,bad", [
    ("normal_reversed", True), ("u_periodic", True), ("v_degree", 2),
    ("u_knots", [0.] * 5 + [0.5] + [1.] * 6), ("v_knots", [0., 1., 0., 1.]),
])
def test_unsupported_parameterization_is_rejected(field, bad):
    row = _frame()
    row["geometry"]["value"][field] = bad
    with pytest.raises(ValueError):
        ruled._patch(row)


def test_only_native_a5_support_families_are_admitted():
    row = _frame()
    row["source_object"]["object_id"] = "cgm-carrier:000001"
    with pytest.raises(ValueError):
        ruled._patch(row)


def test_reversed_shared_polynomial_retains_every_pole_and_its_order():
    left, right = _chart(0), _chart(1)
    ends = np.array([[5., 1., 0.], [0., 1., 0.]])
    curve, error = ruled._common_edge(left, right, ends)
    assert error == 0 and curve["degree"] == 5
    assert curve["knots"] == [0.] * 6 + [1.] * 6
    assert curve["poles"]["points"] == [pair[1] for pair in left[1]["poles"]["rows"][::-1]]
    right[0][2, 0, 2] += 1e-4
    with pytest.raises(ValueError):
        ruled._common_edge(left, right, ends)


def test_partial_linear_ruling_must_exist_on_both_supports():
    chart = _chart()
    ends = np.array([[0., 0.3, 0.], [0., 1., 0.]])
    curve, error = ruled._common_edge(chart, deepcopy(chart), ends)
    assert error == 0 and curve["degree"] == 1
    assert [p["y"] for p in curve["poles"]["points"]] == [0.3, 1.]
    with pytest.raises(ValueError):
        ruled._common_edge(chart, _chart(1), ends)


def test_face_must_have_a_unique_support_on_both_rulings():
    points = np.array([[0., 0., 0.], [5., 0., 0.], [5., 0.6, 0.], [0., 1., 0.]])
    topo = SimpleNamespace(
        faces={"a": {"surface": "s", "loops": {"kind": "classified", "outer": "r", "inner": []}}},
        ring=lambda _: [({"sense": "forward"}, i) for i in range(4)],
        endpoints=lambda i: np.array([points[i], points[(i+1) % 4]]),
    )
    names = {"s"}
    assert ruled._match(topo, {"first": _chart(), "next": _chart(1)}, names) == {"s": "first"}
    with pytest.raises(ValueError):
        ruled._match(topo, {"first": _chart(), "second": _chart()}, names)
    points[2, 2] = 0.1
    with pytest.raises(ValueError):
        ruled._match(topo, {"first": _chart()}, names)


def test_decoder_blockers_must_be_accounted_for():
    source = _frame()
    model = {"geometry": {"surfaces": [source]}}
    baseline = deepcopy(model)
    report = {"check_report": {"entity_counts": {"surfaces_unknown_geometry": 1}}}
    assert ruled.recover_ruled(model, report) is None and model == baseline
    with pytest.raises(ValueError):
        ruled._check_losses(model, {
            "decode_report": {"transfer": {"geometry_transferred": True}, "losses": [
                {"severity": "blocking", "code": {"value": {"namespace": "catia", "code": "unrelated"}}},
            ]},
            "check_report": {"findings": []},
        }, None, set(), set())


def test_finalize_does_not_publish_unproven_or_overwrite_existing_step(tmp_path):
    src = tmp_path / "source.step"
    dst = tmp_path / "result.step"
    src.write_bytes(b"unverified")
    assert ruled.finalize_ruled_step({}, src, dst, {}) is None
    assert not dst.exists()
    dst.write_bytes(b"baseline")
    with pytest.raises(FileExistsError):
        ruled.finalize_ruled_step({}, src, dst, {})
    assert dst.read_bytes() == b"baseline"


def _wrapped_fixture():
    header = b"\xa5\x03\x34\xd4\x01\x00\x00\x19\x15\x09\x0c"
    footer = b"\x00" * 89 + b"\xb2\x03\x2e\x01\x05\x05"

    def encode(chart):
        return (header + struct.pack("<2d", 0, 2) + b"\x05\x09\x0c" + struct.pack("<2d", 0, 1)
                + b"\x01" + chart[0].astype("<f8").tobytes() + b"\x05" * 4 + struct.pack("<6d", 0, 2, 0, 1, 1, 0))

    first, last = _chart(1), _chart()
    last[0][:, :, 0] -= 5
    last[0][:, :, 1] -= 1
    for row in last[1]["poles"]["rows"]:
        for p in row:
            p["x"] -= 5
            p["y"] -= 1
    prefix = b"FINJPL  \x01\x01\x00\x01" + footer
    raw = prefix + encode(first) + footer + encode(last) + footer + encode(_chart()) + b"\xb2\x03xx"
    start = 100 + len(prefix)
    frames = {f"cgm-a5-surface-frame:{start:010d}": first, f"cgm-a5-surface-frame:{start + 482:010d}": last}
    segment = {"byte_offset": 100, "byte_len": len(raw), "data": raw.hex()}
    model = {"native": {"catia": {"finjpl_segments": [segment]}}}
    return model, frames, start + 964


def test_split_chart_uses_original_poles_and_confirms_both_neighbours():
    model, frames, offset = _wrapped_fixture()
    name = ruled._split_frame(model, frames)
    assert name == f"cgm-a5-surface-frame:{offset:010d}"
    assert frames[name][1] == _chart()[1]
    np.testing.assert_array_equal(frames[name][0], _chart()[0])


@pytest.mark.parametrize("position", ["footer", "degree", "corners", "repeated_range"])
def test_split_chart_rejects_damaged_native_record(position):
    model, frames, offset = _wrapped_fixture()
    segment, = model["native"]["catia"]["finjpl_segments"]
    raw = bytearray.fromhex(segment["data"])
    start = offset - segment["byte_offset"]
    raw[{"footer": 16, "degree": start + 46, "corners": start + 54, "repeated_range": start + 347}[position]] ^= 0x40
    segment["data"] = raw.hex()
    with pytest.raises(ValueError):
        ruled._split_frame(model, frames)
    assert len(frames) == 2


@pytest.mark.parametrize("direction", [1, -1])
def test_trimmed_shared_boundary_requires_the_same_entire_polynomial(direction):
    left, right = _chart(), _chart(1)
    ends = np.array([[2.5, 1., 5.], [5., 1., 0.]])[::direction]
    curve, gap = ruled._common_edge(left, right, ends, native_limit=1e-6)
    assert curve["degree"] == 5 and gap == 0.
    p = np.array([[v["x"], v["y"], v["z"]] for v in curve["poles"]["points"]])
    np.testing.assert_allclose(p[[0, -1]], ends, atol=1e-11)
    np.testing.assert_allclose(p[:, 0], np.linspace(2.5, 5., 6)[::direction], atol=1e-11)
    right[0][3, 0, 2] += 1e-4
    with pytest.raises(ValueError):
        ruled._common_edge(left, right, ends, native_limit=1e-6)


def test_trimmed_match_rejects_nonmonotone_or_ambiguous_evidence():
    grid, _ = _chart()
    poly = grid[:, 0].copy()
    poly[:, 0] = [0., 1., 3., 2., 4., 5.]
    assert ruled._bezier_tail(poly, np.array([[2.5, 0., 5.], [5., 0., 0.]])) is None
    edges = [np.array([[2.5, 1., 5.], [5., 1., 0.]]), grid[-1]]
    assert list(ruled._trimmed_match({"a": _chart(), "b": _chart()}, edges)) == ["a", "b"]
    assert list(ruled._trimmed_match({"a": _chart(1)}, edges)) == []


def test_retained_cylinder_intersection_must_equal_the_exact_subcurve():
    chart = _chart()
    interval = [1., 2.]
    value = {"degree": 5, "periodic": False, "knots": [1.] * 6 + [2.] * 6}
    _, poles = ruled._split(chart[0][:, 1], .5)
    assert ruled._retained_trim({}, chart, "cylinder", value, interval, poles, 1e-6) == 0
    poles[2, 2] += 1.e-7
    with pytest.raises(ValueError):
        ruled._retained_trim({}, chart, "cylinder", value, interval, poles, 1e-6)


def test_composed_curve_bound_detects_interior_errors_with_identical_ends():
    grid, _ = _chart()
    uv = np.column_stack([np.linspace(0., 1., 6), np.full(6, .4)])
    poles = .6 * grid[:, 0] + .4 * grid[:, 1]
    assert ruled._composed_gap(grid, uv, poles) < 1e-12
    poles[2, 1] += .1
    assert ruled._composed_gap(grid, uv, poles) > .03
    uv[2, 1] = 2.
    with pytest.raises(ValueError):
        ruled._composed_gap(grid, uv, poles)


def test_original_contour_vertex_packets_must_be_exact_and_unique():
    points = {"a": np.array([1., 2., -2.])}
    raw = b"\x05\x08\x01" + struct.pack("<3f", *points["a"])
    segment = {"byte_len": len(raw), "data": raw.hex()}
    native = {"finjpl_segments": [segment]}
    ruled._original_vertices(native, points)
    with pytest.raises(ValueError):
        ruled._original_vertices(native, {"a": points["a"] + 1.e-11})
    native["finjpl_segments"].append(segment)
    with pytest.raises(ValueError):
        ruled._original_vertices(native, points)


def test_conical_trim_uses_unambiguous_native_pcurve_and_all_derivatives():
    interval = [0., 2.]
    rec = {
        "family": "b", "range": interval, "knots": interval, "degree": 5, "support_id": 301,
        "byte_offset": 64, "extrapolation_sites": 0, "tail": "0700",
        "points": [[0., .4], [2., .4]], "first_derivatives": [[1., 0.], [1., 0.]],
        "second_derivatives": [[0., 0.], [0., 0.]],
    }
    packet = (b"\xb2\x03\x20\x8b\x05\x08\x2d\x01\x15\x09\x0c" + struct.pack("<2d", *interval)
              + b"\x09\x01" + struct.pack("<8d", 0., 2., .4, .4, 1., 1., 0., 0.) + b"\x05"
              + struct.pack("<6d", 0., 0., 0., 0., 0., 2.) + b"\x07\x00")
    mate = {**rec, "support_id": 302, "points": [[9., 2.], [10., 2.]]}
    native = {
        "finjpl_segments": [{"byte_offset": 64, "byte_len": len(packet), "data": packet.hex()}],
        "consolidated_pcurves": [rec, mate],
    }
    chart = _chart()
    value = {"degree": 5, "periodic": False, "knots": [0.] * 6 + [2.] * 6}
    poles = .6 * chart[0][:, 0] + .4 * chart[0][:, 1]
    assert ruled._retained_trim(native, chart, "cone", value, interval, poles, 1e-6) < 1e-12
    rec["second_derivatives"][0][1] = .01
    with pytest.raises(ValueError):
        ruled._pcurve_poles(native, chart[1], interval)
    rec["second_derivatives"][0][1] = 0.
    mate["points"] = rec["points"]
    with pytest.raises(ValueError):
        ruled._pcurve_poles(native, chart[1], interval)


def _trim_case():
    records, data = [], bytearray()

    def mapping(selector, src, dst):
        fit = 2e-4
        fields = b"\x0a" + struct.pack("<H5d", selector, *dst, fit, *src)
        payload = b"\x82\x04\x11\x04\x12" + fields + struct.pack("<d", fit)
        sites = {5508: {"kind": "both", "lower": dst[0], "upper": dst[1]},
                 5510: {"kind": "lower", "parameter": dst[0]}, 5511: {"kind": "absent"}}
        records.append({
            "class": 37, "width": 1, "flag": 3, "byte_offset": len(data), "header_token": 5,
            "payload": payload.hex(),
            "data": {"kind": "domain25", "selector": selector, "sites": sites[selector],
                     "source": {"kind": "sampled", "range": src}, "target_range": dst,
                     "accuracy": {"closure": "fitted", "signed": fit, "fit_tolerance": fit}},
        })
        data.extend(b"\xb2\x03\x25" + bytes([len(payload), 5]) + payload)

    mapping(5510, [0., 2.], [1., 3.])
    mapping(5511, [1., 3.], [0., 2.])
    mapping(5508, [5., 6.], [1., 2.])
    mapping(5511, [.5, 1.], [5., 6.])
    native = {"consolidated_a_class25_maps": [], "consolidated_domain_relations": records,
              "finjpl_segments": [{"byte_offset": 0, "byte_len": len(data), "data": data.hex()}]}
    cylinder = {"kind": "cylinder", "radius": 1., "origin": {"x": 0., "y": 0., "z": 0.},
                "axis": {"x": 0., "y": 0., "z": 1.}, "ref_direction": {"x": 1., "y": 0., "z": 0.}}
    cone = {**cylinder, "kind": "cone", "origin": {"x": 0., "y": 0., "z": -1.},
            "radius": 0., "half_angle": np.pi / 4}
    points = np.array([[1., y, 0.] for y in (-.001, 0., .001, .002)])
    topo = SimpleNamespace(endpoints=lambda e: points[list(e["ends"].values())])

    def trace(i, interval, surface, a, b):
        edge = {"ends": {"start": i, "end": i+1}, "carrier": {"param_range": interval}}
        return edge, "shared_patch", surface, np.linspace(points[a], points[b], 6)

    traces = {"before": trace(0, [0., 1.], cone, 0, 2), "middle": trace(1, [1., 2.], cylinder, 1, 2),
              "after": trace(2, [1., 3.], cylinder, 1, 3)}
    return native, topo, traces, points


def test_native_domain_maps_prove_trim_endpoints_and_do_not_edit_the_traces():
    native, topo, traces, _ = _trim_case()
    saved = [poles.copy() for _, _, _, poles in traces.values()]
    evidence = ruled._retained_evidence(native, topo, traces)
    assert {item["edge"] for item in evidence} == traces.keys()
    assert all(max(item["trim_endpoint_gap_mm"]) < 1e-12 for item in evidence)
    for item, poles in zip(traces.values(), saved):
        np.testing.assert_array_equal(item[3], poles)


@pytest.mark.parametrize("failure", ["vertex", "cylinder", "cone", "payload", "unproven", "duplicate", "subcurve"])
def test_retained_trim_rejects_unrelated_or_damaged_proofs(failure):
    native, topo, traces, points = _trim_case()
    if failure == "vertex":
        points[1, 1] += .0001
    elif failure == "cylinder":
        traces["middle"][2]["radius"] += .01
    elif failure == "cone":
        traces["before"][2]["origin"]["z"] += .001
    elif failure == "payload":
        segment, = native["finjpl_segments"]
        segment["data"] = segment["data"][:-2] + "00"
    elif failure == "unproven":
        native["consolidated_domain_relations"][0]["data"]["accuracy"]["signed"] = .0004
    elif failure == "duplicate":
        native["consolidated_domain_relations"].append(native["consolidated_domain_relations"][0])
    else:
        traces["middle"][3][3, 1] += 1.e-6
    with pytest.raises(ValueError):
        ruled._retained_evidence(native, topo, traces)
