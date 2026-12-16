"""Small native packet and trim fixtures, independent of vendor files."""

from copy import deepcopy
import struct
from types import SimpleNamespace

import numpy as np
import pytest

from cad_skill_core.modeling3d import catia_offsets as offsets


def _stream():
    plane = b"\xb2\x03\x27\x03\x05ABC"
    spline = b"\xa6\x03\x34" + struct.pack("<IBB", 4, 4, 68) + b"DEFG"
    directory = b"\x02\x00\x00" + bytes(16) + struct.pack("<I", len(plane + spline))
    return directory + plane + spline


def test_stream_uses_declared_extent_and_delta_tags():
    raw = _stream()
    assert offsets._read_records(raw, 1024, [1055]) == {
        1: (1047, 0x27, b"ABC"), 69: (1055, 0x34, b"DEFG")}
    assert offsets._ref(69, b"\x04\x44", 0) == (1, 2)
    assert offsets._ref(1, b"\x06\x43", 0) == (69, 2)
    assert offsets._ref(2, b"\x05", 0) == (1, 1)


@pytest.mark.parametrize("mode", ["count", "short", "wrong-width", "outside"])
def test_stream_rejects_inconsistent_directory(mode):
    raw = bytearray(_stream())
    if mode == "count":
        raw[0] = 1
    if mode == "short":
        raw = raw[:-1]
    if mode == "wrong-width":
        raw[-6] = 8
    with pytest.raises(ValueError):
        offsets._read_records(raw, 1024, [1055 if mode != "outside" else 0])


def _display():
    return (b"CATCGRCont\x01\x06\x02" + b"\x05\x08\x01" + struct.pack("<3f", 2., 4., 8.)
            + b"\x05\x08\x01" + struct.pack("<3f", 1., 3., 9.)
            + b"\x54" + struct.pack("<IH", 102, 0) + b"\x54" + struct.pack("<IH", 17, 0))


def test_display_uses_tag_order_and_rejects_duplicate_or_missing_ids():
    raw = _display()
    points = offsets._cache(raw, {17, 102})
    assert points[17].tolist() == [1., 3., 9.]
    assert points[102].tolist() == [2., 4., 8.]
    with pytest.raises(ValueError):
        offsets._cache(raw, {17, 19})
    with pytest.raises(ValueError):
        offsets._cache(raw + raw[-7:], {17, 102})


def _pc():
    values = np.array([[0., 0.], [1., 2.]])
    first, second = np.array([[1., 2.], [1., 2.]]), np.zeros((2, 2))
    end = struct.pack("<2d", 0., 1.)
    raw = (b"\x05\x15\x09\x0c" + end + b"\x09\x01" + values.T.tobytes() + first.T.tobytes()
           + b"\x01" + second.T.tobytes() + end + b"\x07\x00")
    return raw, {"degree": 5, "family": "b", "knots": [0., 1.], "range": [0., 1.],
                 "extrapolation_sites": 0, "tail": "0700", "points": values.tolist(),
                 "first_derivatives": first.tolist(), "second_derivatives": second.tolist()}


def _fixture():
    pc, record = _pc()
    cgm = object.__new__(offsets._CGM)
    cgm.records = {
        73: (73, 0x20, b""), 74: (74, 0x20, b""), 75: (75, 0x23, b"\x82\x09\x05"),
        80: (80, 6, b"\x82\x15\x19\x88"),
        96: (96, 0x37, b""), 97: (97, 0x27, b"\xe4\xd9" + struct.pack("<6d", 3., .4, -4., 4., -1., 1.)),
        98: (98, 0x20, pc), 99: (99, 0x20, b"\x0d" + pc[1:]), 100: (100, 0x23, b"\x82\x09\x05"),
    }
    cut = struct.pack("<BdBdB", 0x80, .4, 5, .4, 5)
    for i, suffix in enumerate((b"\x8a", cut, cut, b"\x85"), 110):
        cgm.records[i] = (i, 6, b"\x83" + bytes(4 * (i - t) + 1 for t in (100, 98, 99)) + suffix)
    cgm.pcurves = {98: record, 99: deepcopy(record)}
    cgm.edges = {"a": (100, 60, 61, 110, 111), "b": (100, 61, 62, 112, 113)}
    cgm.vertices = {"p": 60, "s": 61, "q": 62}
    cgm.active = {61: {111, 112}}
    cgm.incident = {61: {80, 111, 112}}
    cgm.uses = {100: ["a", "b"]}
    cgm.cache = {61: np.array([.8, 3.3997, .4])}
    knots, poles = cgm.pcurve(98)
    coords = [{"x": v, "y": 3 + u, "z": .4} for u, v in poles[0]]
    curve = {"kind": "nurbs", "degree": 5, "periodic": False, "knots": np.repeat(knots, 6).tolist(),
             "poles": {"kind": "polynomial", "points": coords}}
    edges = {"a": {"carrier": {"param_range": [0., 1.]}, "ends": {"start": "p", "end": "s"}, "value": curve},
             "b": {"carrier": {"param_range": [0., 1.]}, "ends": {"start": "s", "end": "q"},
                   "value": {"kind": "unknown"}}}
    topo = SimpleNamespace(vertices={"s": cgm.cache[61].copy()}, edges=edges, curve=lambda edge: edge["value"])
    return cgm, topo


def test_shared_parameter_preserves_both_edges_and_exact_subcurves():
    cgm, topo = _fixture()
    t, earlier, (peer, later, vertex, tag, point, old) = offsets._pieces(cgm, topo, "a")
    assert (t, peer, vertex, tag, old) == (.4, "b", "s", 61, 80)
    assert np.array_equal(earlier[-1], later[0])
    np.testing.assert_allclose(point, [.8, 3.4, .4], rtol=0, atol=1.e-14)
    for part, (a, b) in ((earlier, (0., t)), (later, (t, 1.))):
        samples = np.linspace(a, b, 27)
        values = offsets.rb._basis(np.linspace(0., 1., 27), 5) @ part
        np.testing.assert_allclose(values[:, 0], 2 * samples, rtol=0, atol=1.e-14)
        np.testing.assert_allclose(values[:, 1], 3 + samples, rtol=0, atol=1.e-14)


@pytest.mark.parametrize("mode", ["missing-parameter", "different-parameter", "altered-copy", "new-owner",
                                  "third-edge", "wrong-vertex", "wrong-support", "shifted-cache", "pole",
                                  "wrong-derivative", "different-cache", "range", "nonfinite"])
def test_unproven_split_is_rejected(mode):
    cgm, topo = _fixture()
    if mode == "missing-parameter":
        cgm.active[61].remove(112)
    if mode in ("different-parameter", "altered-copy"):
        header = cgm.records[112][2][:4]
        other = .41 if mode == "different-parameter" else .4
        cgm.records[112] = (112, 6, header + struct.pack("<BdBdB", 0x80, other, 5, .41, 5))
    if mode == "new-owner":
        cgm.uses[75] = ["other"]
    if mode == "third-edge":
        cgm.uses[100].append("other")
    if mode == "wrong-vertex":
        cgm.vertices["s"] = 67
    if mode == "wrong-support":
        cgm.records[96] = (96, 0x27, b"")
    if mode == "shifted-cache":
        topo.vertices["s"][0] += .001
        cgm.cache[61][0] += .001
    if mode == "pole":
        topo.edges["a"]["value"]["poles"]["points"][2]["x"] += 1.e-10
    if mode == "wrong-derivative":
        cgm.pcurves[98]["first_derivatives"][1][1] = .99
    if mode == "different-cache":
        topo.vertices["s"][0] += .00001
    if mode == "range":
        topo.edges["b"]["carrier"]["param_range"][0] = .2
    if mode == "nonfinite":
        cgm.pcurves[98]["points"][1][1] = float("nan")
    with pytest.raises(ValueError):
        offsets._pieces(cgm, topo, "a")


def test_three_matching_values_are_required_for_an_interior_isoparameter():
    assert offsets._triple(struct.pack("<BdBdBd", 0x80, .25, 5, .25, 0, .25)) == .25
    with pytest.raises(ValueError):
        offsets._triple(struct.pack("<BdBdBd", 0x80, .25, 5, .25, 0, .251))


def test_only_the_active_knot_interval_is_sampled():
    _, topo = _fixture()
    points = offsets._samples(topo.edges["a"]["value"], (.2, .8))
    np.testing.assert_allclose(points[[0, -1]], [[.4, 3.2, .4], [1.6, 3.8, .4]], atol=1.e-14, rtol=0)
    with pytest.raises(ValueError):
        offsets._samples(topo.edges["a"]["value"], (.2, 1.1))


def test_failed_recovery_does_not_commit_partial_mutations(monkeypatch):
    model = {"geometry": {"points": [1, 2, 3]}}
    expected = deepcopy(model)

    def partial(trial, report):
        trial["geometry"]["points"].append(4)
        raise ValueError

    monkeypatch.setattr(offsets, "_recover", partial)
    assert offsets.recover_offsets(model, {}) is None
    assert model == expected


@pytest.mark.parametrize("mode", ["ok", "wrong-record", "wrong-cache", "wrong-uv", "wrong-kind"])
def test_cache_is_cross_checked_against_inactive_and_active_torus_curves(mode):
    cgm, topo = _fixture()
    cgm.records[96] = (96, 0x2b, b"")
    cgm.records[74] = (74, 0x20, b"\x57")
    cgm.cache[61] = np.array([2., 4., .4], dtype="<f4").astype(float)
    update = {"vertex_record": 61, "inactive_parameter": 80, "continuation_endpoint_record": 61}
    active = cgm.pcurve(99)
    historical = deepcopy(active)
    historical[1][0, 0] = active[1][-1, -1]
    cgm.pcurve = lambda tag: {99: active, 74: historical}[tag]
    if mode == "wrong-record":
        update["continuation_endpoint_record"] = 62
    if mode == "wrong-cache":
        cgm.cache[61][0] += 1.e-6
    if mode == "wrong-uv":
        historical[1][0, 0, 0] += 1.e-8
    if mode == "wrong-kind":
        cgm.records[96] = (96, 0x37, b"")
    if mode == "ok":
        offsets._history(cgm, topo, {"s": update}, {"a": {}})
        assert update["torus_uv_gap"] == 0.
        assert update["cached_untrimmed_endpoint_of"] == "a"
    else:
        with pytest.raises(ValueError):
            offsets._history(cgm, topo, {"s": update}, {"a": {}})


def _flat_net():
    points = np.array([[[float(x), float(y), 0.] for y in (0, 1)] for x in range(6)])
    u, v = struct.pack("<2d", 0., 5.), struct.pack("<2d", 0., 1.)
    data = b"\x15\x09\x0c" + u + b"\x05\x09\x0c" + v + b"\x01" + points.tobytes()
    return data, {
        "kind": "nurbs", "normal_reversed": False, "u_periodic": False, "v_periodic": False,
        "u_degree": 5, "v_degree": 1, "u_knots": [0.] * 6 + [5.] * 6, "v_knots": [0., 0., 1., 1.],
        "poles": {"kind": "polynomial", "rows": [[dict(zip("xyz", p)) for p in row] for row in points]},
    }


@pytest.mark.parametrize("mode", ["net", "degree", "normal", "knots", "raw", "infinite"])
def test_source_frame_and_spline_must_agree(mode):
    pytest.importorskip("OCP")
    data, values = _flat_net()
    if mode == "net":
        values["poles"]["rows"][1][1]["z"] += 1.e-12
    if mode == "degree":
        values["u_degree"] = 4
    if mode == "normal":
        values["normal_reversed"] = True
    if mode == "knots":
        values["v_knots"] = [0., 0., 1.1, 1.1]
    if mode == "raw":
        data = data[:-1]
    if mode == "infinite":
        values["poles"]["rows"][1][1]["x"] = np.inf
    with pytest.raises(ValueError):
        offsets._spline(values, data)


def test_offset_preserves_native_coordinates_and_bounded_orientation():
    geometry = pytest.importorskip("OCP.Geom")
    raw, surface = _flat_net()
    base = offsets._spline(surface, raw)
    native = geometry.Geom_OffsetSurface(base, -.3)
    fitted, error = offsets._fit_offset(native, {"lower": [.2, .1], "upper": [4., .8]}, surface)
    assert error < 1.e-10
    chart = offsets._spline(fitted)
    np.testing.assert_allclose(chart.Value(.5, .6).Coord(), [.5, .6, -.3], atol=1.e-10, rtol=0)
    trace = offsets._trace(chart, 1, .4, .2, 4.)
    np.testing.assert_allclose(trace(np.array([0., 1.])), [[.2, .4, -.3], [4., .4, -.3]], atol=1.e-10, rtol=0)
    with pytest.raises(ValueError):
        offsets._fit_offset(native, {"lower": [.2, .1], "upper": [5.2, .8]}, surface)
