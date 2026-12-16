"""Native carrier reconstruction, with no external or display geometry fixture."""

from types import SimpleNamespace
import math
import struct

import numpy as np
import pytest

from cad_skill_core.modeling3d.catia_cgr_surfaces import (
    _Contact, _Frames, _Ruled, _basis5, _source_cone, recover_cgr_surfaces,
)


def _point(x, y, z):
    return dict(x=x, y=y, z=z)


def _source(kind, index):
    return dict(format="catia", object_id=f"cgm-{kind}:{index:06x}", instance_path=[])


def _frame(code, payload, *, large=False):
    if large:
        return struct.pack("<BBBIB", 0xA5, 3, code, len(payload), 5) + payload
    return bytes([0xB2, 3, code, len(payload), 5]) + payload


def _segment(buf):
    return dict(byte_offset=100, byte_len=len(buf), data=buf.hex())


def _pc(buf, side):
    record = dict(id=f"contact:{side}", byte_offset=100 + len(buf), degree=5, family="b",
                  extrapolation_sites=0, tail="0700", range=[0., 1.], knots=[0., 1.],
                  points=[[0., side], [1., side]], first_derivatives=[[1., 0.]]*2,
                  second_derivatives=[[0., 0.]]*2)
    data = bytes((5, 21, 9, 12)) + struct.pack("<2d", 0., 1.) + bytes(2)
    for key in ("points", "first_derivatives", "second_derivatives"):
        if key == "second_derivatives":
            data += b"\x00"
        data += np.array(record[key], dtype="<f8").T.tobytes()
    buf.extend(_frame(0x20, data + struct.pack("<2d", 0., 1.) + b"\x07\x00"))
    return record


def _model():
    # Quarter of a unit circular cylinder. Both limits touch plane carriers.
    velocity = [0., 0., 1.] * 3 + [0.]
    rows = [[1., 0., z, 0., 1., z, 0., 0., z, math.pi/2] for z in (0., 1.)]

    def data(values):
        return dict(first_limit=_point(*values[:3]), second_limit=_point(*values[3:6]),
                    center=_point(*values[6:9]), angle=values[9])

    sites = [dict(knot=float(k), multiplicity=6, site=dict(data(row),
                  first_derivative=data(velocity), second_derivative=data([0.]*10))) for k, row in enumerate(rows)]
    definition = dict(kind="rolling_ball_jet", stations=sites, degree=5)
    a = struct.pack("<62d", 0., 1., *rows[0], *rows[1], *velocity, *velocity, *([0.]*20))
    tail = struct.pack("<5dB2dB5x3d", 0., 1., 0., 1., 1., 5, 0., 1., 5, 0., 1., 1.)
    payload = bytes((9, 21, 9, 12)) + a + tail
    one, = struct.unpack("<Q", struct.pack("<d", 1.))
    packet = dict(frame=dict(byte_offset=100, payload=payload.hex()), site_count=2, raw_control=5,
                  reference_scalar_bits=one, reference_scalar_repeat_bits=one, scalar_jet=dict(kind="absent"),
                  current_u_bits=[0, one], maximal_u_bits=[0, one], current_v_bits=[0, one], maximal_v_bits=[0, one])
    buf = bytearray(_frame(0x32, payload, large=True) + _frame(0x37, bytes(4)))
    params = []
    for i, values in enumerate(([1.], [1., 1.], [1.], [1., 1.])):
        frame = _frame(0x18, bytes([5 + 4*i, 1]) + np.asarray(values, "<f8").tobytes())
        params.append(dict(byte_offset=100+len(buf), byte_len=len(frame), control=1,
                           payload=dict(kind="tuple", values=values)))
        buf.extend(frame)
    pcs = [_pc(buf, side) for side in (0, 1)]
    native = dict(finjpl_segments=[_segment(buf)], consolidated_rolling_ball_continuations=[packet],
                  consolidated_parameter_points=params, consolidated_pcurves=pcs, consolidated_domain_relations=[])
    limits = []
    for side in (0, 1):
        points = [_point(1-side, side, z) for z in [0., .2, .4, .6, .8, 1.]]
        value = dict(kind="nurbs", degree=5, periodic=False, knots=[0.]*6 + [1.]*6,
                     poles=dict(kind="polynomial", points=points))
        limits.append(dict(id=f"catia:rolling-ball:limit#100:{side}", geometry=dict(kind="solved", value=value)))

    xy = [(1, 0), (0, 1), (-1, 1), (-1, -1), (1, -1)]
    xyz = [[x, y, z] for x, y in xy for z in (0, 1)]
    points = [dict(position=_point(*v), source_object=_source("vertex", i)) for i, v in enumerate(xyz)]
    vertices = [dict(tag=i, index=i, xyz=v) for i, v in enumerate(xyz)]
    faces, edges, surfaces = [], [], []
    labels = {}
    normals = [None, (0, 1, 0), (-1, 0, 0), (0, -1, 0), (1, 0, 0), (0, 0, -1), (0, 0, 1)]
    loops = [[i, (i+2) % 10, (i+2) % 10 + 1, i+1] for i in range(0, 10, 2)]
    for i, loop in enumerate(loops + [[8, 6, 4, 2, 0], [1, 3, 5, 7, 9]]):
        normal = normals[i]
        value = (dict(kind="plane", origin=_point(*xyz[loop[0]]), normal=_point(*normal))
                 if normal else dict(kind="unknown"))
        surfaces.append(dict(id=f"s{i}", source_object=_source("carrier", i),
                             geometry=dict(kind="solved", value=value)))
        ring = []
        for u, v in zip(loop, loop[1:]+loop[:1]):
            key = tuple(sorted((u, v)))
            if key not in labels:
                labels[key] = len(edges)
                edges.append(dict(tag=len(edges), index=len(edges), forward_face=i,
                                  faces=[], vertices=[u, v], payload=""))
            edge = labels[key]
            edges[edge]["faces"].append(i)
            ring.append([u, v, edge])
        faces.append(dict(tag=i, index=i, payload="", outward_loops=[ring]))
    graph = dict(vertices=vertices, faces=faces, edges=edges, orientation_source="exact_directed_triangle_boundary_cancellation")
    geo = dict(procedural_surfaces=[dict(id="jet", definition=definition)], curves=limits, points=points, surfaces=surfaces)
    primary = dict(dialect="catia:standard-nested", admission=dict(kind="admitted"))
    model = dict(native=dict(catia=native), geometry=geo, units=dict(length="millimeter", angle="radian"),
                 ir_version="11", fragment=False, scope=dict(model=True), source=dict(identity=dict(dialects=dict(primary=primary))))
    return model, graph, dict(points=np.asarray(xyz, dtype=float))


def test_recover_native_jet_without_using_any_tessellation():
    model, graph, arrays = _model()
    surfaces, curves, proof = recover_cgr_surfaces(model, graph, arrays)
    assert list(surfaces) == [0] and set(curves) == {0, 1, 2, 3}
    assert proof["jets"][0]["conversion_gap_mm"] < 2e-7
    assert proof["jets"][0]["plane_for_orientation"] == 1
    for e, (curve, domain) in curves.items():
        assert domain == [0., 1.]
        poles = curve["poles"]["points"]
        ends = [[p[k] for k in "xyz"] for p in (poles[0], poles[-1])]
        np.testing.assert_allclose(ends, arrays["points"][graph["edges"][e]["vertices"]], atol=1e-12)


@pytest.mark.parametrize("fault", ["trim", "slope", "control", "tip", "point", "units", "plane",
                                   "trim_bytes", "duplicate", "orientation", "adjacent", "truncated", "budget"])
def test_contradiction_never_yields_partial_carriers(fault):
    model, graph, arrays = _model()
    geo, native = model["geometry"], model["native"]["catia"]
    if fault == "trim":
        native["consolidated_parameter_points"][0]["payload"]["values"][0] = .5
    elif fault == "slope":
        native["consolidated_pcurves"][0]["first_derivatives"][0][0] += .001
    elif fault == "control":
        geo["curves"][0]["geometry"]["value"]["poles"]["points"][1]["z"] += 1e-12
    elif fault == "tip":
        geo["procedural_surfaces"][0]["definition"]["stations"][0]["site"]["angle"] = 0.
    elif fault == "point":
        arrays["points"][0, 0] += 1e-9
    elif fault == "units":
        model["units"]["length"] = "inch"
    elif fault == "plane":
        geo["surfaces"][1]["geometry"]["value"]["origin"]["y"] += 1e-3
    elif fault == "trim_bytes":
        segment = native["finjpl_segments"][0]
        segment["data"] = segment["data"][:-2] + "ff"
    elif fault == "duplicate":
        native["consolidated_pcurves"] *= 2
    elif fault == "orientation":
        graph["edges"][1]["vertices"].reverse()
    elif fault == "adjacent":
        graph["edges"][0]["faces"][1] = 6
    elif fault == "budget":
        native["finjpl_segments"] *= 257
    else:
        native["finjpl_segments"][0]["data"] = "00"
    with pytest.raises(ValueError):
        recover_cgr_surfaces(model, graph, arrays)


def test_zero_angle_keeps_the_original_station():
    jet = object.__new__(_Contact)
    jet.u = np.array([0., 1.])
    row = np.array([4., 5., 6., 4., 5., 6., 0., 5., 6., 0.])
    jet.spans = np.tile(row, (1, 6, 1))
    with np.errstate(all="raise"):
        pts = jet.arc(0., np.linspace(0., 1., 9))
    np.testing.assert_array_equal(pts, np.tile([4., 5., 6.], (9, 1)))


def _ruled_frame(width=1.):
    knots = [0., 1.]
    # Two linear generating curves separated by one in Y.
    points = [[x, 0., 0., x, 1., 0.] for x in knots]
    derivatives = [[1., 0., 0., 1., 0., 0.]] * 2
    raw = np.array([points, derivatives, np.zeros((2, 6))], "<f8").tobytes()
    body = bytes((9, 21, 9, 12)) + struct.pack("<2d", *knots) + raw
    body += struct.pack("<6d", 0., 1., 0., 2.*width, 0., width)
    after = bytes((130,)) + bytes(7) + struct.pack("<8d", 0., 0., -1., 0., 0., 1., 0., 2.*width)
    buf = _frame(0x39, body, large=True) + _frame(0x38, after)
    return SimpleNamespace(frames=_Frames(dict(finjpl_segments=[_segment(buf)])))


def test_ruled_packet_uses_the_complete_width_and_both_native_limits():
    frame = _Ruled(_ruled_frame(), 100)
    uv = np.array([[0., 0.], [.3, 1.], [1., 2.]])
    np.testing.assert_allclose(frame.evaluate(uv), np.c_[uv, np.zeros(3)], atol=1e-14)
    value = frame.surface()
    assert value["v_knots"] == [0., 0., 2., 2.]
    assert value["poles"]["rows"][-1][1] == _point(1., 2., 0.)
    with pytest.raises(ValueError):
        _Ruled(_ruled_frame(1.0001), 100)


def test_biquintic_lift_preserves_knot_limits_and_rejects_extrapolation():
    k = [0.]*6 + [.5]*3 + [1.]*6
    matrix = _basis5(k, np.array([0., .2, .5, .8, 1.]))
    np.testing.assert_array_equal(matrix[[0, -1]], np.eye(9)[[0, -1]])
    np.testing.assert_allclose(matrix.sum(axis=1), 1.)
    with pytest.raises(ValueError):
        _basis5(k, np.array([1.0000000001]))


def test_cone_uses_recorded_normal_tolerance_and_exact_binary32_identity():
    angle = math.pi / 4
    center = [0., 0., 1.]
    q = [*center, *np.eye(3).ravel(), angle, 1., 0., math.pi, 0., 2., 1., 1., 0., 0., math.pi]
    buf = _frame(0x29, struct.pack("<23d", *q))
    frames = _Frames(dict(finjpl_segments=[_segment(buf)]))
    src = SimpleNamespace(frames=frames, relation=lambda domain: (0, .0001))
    support = dict(kind="cone", radius=0., ratio=1., half_angle=float(np.float32(angle)),
                   origin=_point(0., 0., float(np.float32(1-1/math.tan(angle)))),
                   axis=_point(0., 0., 1.), ref_direction=_point(1., 0., 0.))
    pts = np.array([[1., 0., 1.], [0., 1.00012, 1.], [-1., 0., 1.]])
    result = _source_cone(src, support, pts, 1.)
    assert result["source_normal_gap_mm"] == pytest.approx(.00012 / math.sqrt(2))
    pts[1, 1] += .00003
    with pytest.raises(ValueError):
        _source_cone(src, support, pts, 1.)
    pts[1, 1] = 1.
    support["origin"]["x"] = 1e-10
    with pytest.raises(ValueError):
        _source_cone(src, support, pts, 1.)


def test_record_cannot_overlap_segments_even_if_bytes_agree():
    seg = _segment(bytes(20))
    with pytest.raises(ValueError):
        _Frames(dict(finjpl_segments=[seg, dict(seg, byte_offset=119)]))
    frames = _Frames(dict(finjpl_segments=[seg, dict(seg, byte_offset=120)]))
    with pytest.raises(ValueError):
        frames.take(119, 2)
