"""Analytic CGR edge carrier tests with synthetic native labels."""

import math
from struct import pack

import numpy as np
import pytest

from cad_skill_core.modeling3d.catia_cgr_edges import (
    _limits, prefer_native_cones, prefer_native_cylinders, recover_cgr_edges,
)


def _xyz(coords):
    return dict(zip("xyz", map(float, coords)))


def _row(prefix, tag, value):
    row = {"source_object": {"format": "catia", "object_id": f"cgm-{prefix}:{tag:06x}", "instance_path": []}}
    if prefix == "vertex":
        row["position"] = _xyz(value)
    else:
        row["geometry"] = {"kind": "solved", "value": value}
    return row


def _sample(kind="circle", reverse=False):
    z, x, origin = (0, 0, 1), (1, 0, 0), (0, 0, 0)
    radius = 2 if kind == "crossing" else 1
    cyl = {"kind": "cylinder", "origin": _xyz(origin), "radius": radius,
           "axis": _xyz(z), "ref_direction": _xyz(x)}
    other = {"kind": "plane", "origin": _xyz(origin), "normal": _xyz(z)}
    left = {"tag": 10, "payload": (b"33" + pack(">6f", *origin, 0, 0, radius)).hex()}
    right = {"tag": 11, "payload": "3332", "mesh_plane_normal": z}
    edge = {"index": 0, "tag": 30, "faces": [0, 1], "vertices": [0, 1], "payload": ""}
    curves = []
    if kind == "circle":
        circle = {"kind": "circle", "center": _xyz(origin), "radius": 1,
                  "axis": _xyz(z), "ref_direction": _xyz(x)}
        curves.append(_row("edge-support", 30, circle))
        edge["payload"] = (b"37" + pack(">4f", *origin, 1)).hex()
        samples = [[1, 0, 0], [.6, .8, 0], [-1, 0, 0]]
        samples.insert(2, [0, 1, 0])
        samples.insert(3, [-.6, .8, 0])
    elif kind == "line":
        other.update(origin=_xyz(x), normal=_xyz(x))
        right["mesh_plane_normal"] = x
        samples = [[1, 0, 0], [1, 0, 3]]
        edge["payload"] = "3336"
    elif kind == "ellipse":
        other["normal"] = _xyz((0, .6, .8))
        right["mesh_plane_normal"] = [0, .6, .8]
        samples = [[math.sin(t), -math.cos(t), .75 * math.cos(t)] for t in (0, .3, .7)]
    elif kind in ("crossing", "bisector"):
        other = {**cyl, "axis": _xyz((0, 1, 0)), "radius": 1}
        right["payload"] = (b"33" + pack(">6f", *origin, 0, 1, 1)).hex()
        samples = [[t, math.sqrt(radius**2 - t*t), math.sqrt(1 - t*t)] for t in (.3, .2, .1)]
    else:
        raise ValueError(kind)
    pts = np.float32(samples).astype(float)[::-1 if reverse else 1]
    points = pts[[0, -1]]
    model = {"units": {"length": "millimeter", "angle": "radian"}, "geometry": {
        "surfaces": [_row("carrier", 10, cyl), _row("carrier", 11, other)], "curves": curves,
        "points": [_row("vertex", 20 + i, p) for i, p in enumerate(points)],
    }}
    graph = {"faces": [left, right], "edges": [edge], "vertices": [{"tag": 20}, {"tag": 21}]}
    arrays = {"points": points, "xyz": pts, "line_indices": np.arange(len(pts)),
              "line_offsets": np.array([0, len(pts)])}
    return model, graph, arrays


@pytest.mark.parametrize(("support", "expected"), [
    ("circle", "circle"), ("line", "line"), ("ellipse", "ellipse"), ("bisector", "ellipse"), ("crossing", "nurbs"),
])
@pytest.mark.parametrize("reverse", [True, False])
def test_solved_locus_matches_both_native_endpoints_and_traversal(support, expected, reverse):
    args = _sample(support, reverse)
    curves, report = recover_cgr_edges(*args)
    curve, (lo, hi) = curves[0]
    assert curve["kind"] == expected and hi > lo
    assert report["counts"] == {expected: 1}
    assert report["max_sample_error_mm"] < 1e-6
    assert report["max_spline_error_mm"] <= 2e-7
    assert report["approximate"] == (expected == "nurbs")

    def vector(item):
        return np.array([item[k] for k in "xyz"])

    if expected == "line":
        values = [vector(curve["origin"]) + t * vector(curve["direction"]) for t in (lo, hi)]
    elif expected == "nurbs":
        poles = curve["poles"]["points"]
        values = [vector(poles[0]), vector(poles[-1])]
    else:
        u = vector(curve.get("major_direction", curve.get("ref_direction")))
        v = np.cross(vector(curve["axis"]), u)
        a = curve.get("major_radius", curve.get("radius"))
        b = curve.get("minor_radius", curve.get("radius"))
        values = [vector(curve["center"]) + a * math.cos(t) * u + b * math.sin(t) * v for t in (lo, hi)]
    np.testing.assert_allclose(values, args[-1]["points"], rtol=0, atol=1e-6)


@pytest.mark.parametrize("fault", [
    "circle_radius", "sphere_tag", "unknown_curve", "moved_point", "non_monotone", "no_branch", "bad_units",
    "surface_payload", "unexpected_label", "missing_surface", "missing_axis", "reversed_endpoint",
    "nonfinite_sample", "nonfinite_radius", "negative_face", "negative_point", "bad_polyline", "bad_index",
    "same_face",
])
def test_ambiguous_or_changed_evidence_cannot_supply_an_edge(fault):
    model, graph, arrays = _sample()
    g = model["geometry"]
    if fault == "circle_radius":
        g["curves"][0]["geometry"]["value"]["radius"] = 2
    elif fault == "sphere_tag":
        graph["faces"][0]["payload"] = "3335"
    elif fault == "unknown_curve":
        g["curves"].clear()
    elif fault == "moved_point":
        arrays["xyz"][1, 1] = .8125
    elif fault == "non_monotone":
        arrays["line_indices"][[1, 2]] = [2, 1]
    elif fault == "no_branch":
        arrays.update(line_indices=np.array([0, 4]), line_offsets=np.array([0, 2]))
    elif fault == "bad_units":
        model["units"]["length"] = "meter"
    elif fault == "surface_payload":
        graph["faces"][0]["payload"] = "3333" + "00" * 24
    elif fault == "unexpected_label":
        g["curves"].append(g["curves"][0])
    elif fault == "missing_surface":
        g["surfaces"].pop()
    elif fault == "missing_axis":
        g["surfaces"][0]["geometry"]["value"]["axis"] = _xyz((0, 0, 0))
    elif fault == "reversed_endpoint":
        graph["edges"][0]["vertices"].reverse()
    elif fault == "nonfinite_sample":
        arrays["xyz"][2, 1] = np.nan
    elif fault == "nonfinite_radius":
        g["surfaces"][0]["geometry"]["value"]["radius"] = np.inf
        graph["faces"][0]["payload"] = (b"33" + pack(">6f", 0, 0, 0, 0, 0, np.inf)).hex()
    elif fault == "negative_face":
        graph["edges"][0]["faces"][0] = -2
    elif fault == "negative_point":
        graph["edges"][0]["vertices"][1] = -1
    elif fault == "same_face":
        graph["edges"][0]["faces"][1] = 0
    elif fault == "bad_polyline":
        arrays["line_offsets"][1] += 1
    elif fault == "bad_index":
        arrays["line_indices"][2] = -3
    with pytest.raises((KeyError, ValueError)):
        recover_cgr_edges(model, graph, arrays)


def test_coordinate_precision_is_local_and_capped():
    small = np.array([[1., 2., 3.]])
    assert _limits(small, [])[0] == 2e-5
    assert _limits(np.array([[0., 700., 0.]]), [])[0] == 2**-15
    assert _limits(np.array([[0., 700.000000001, 0.]]), [])[0] == 2e-5
    assert _limits(np.array([[0., 1e6, 0.]]), [])[0] == 1e-4


def _model(supports, raw):
    return {
        "units": {"length": "millimeter", "angle": "radian"},
        "geometry": {"surfaces": [_row("carrier", i + 10, s) for i, s in enumerate(supports)]},
        "native": {"catia": {"finjpl_segments": [{"byte_offset": 200, "byte_len": len(raw), "data": raw.hex()}]}},
    }


def _loop(points, face, payloads):
    face["outward_loops"] = [[[i, (i + 1) % 4, i] for i in range(4)]]
    edges = [{"index": i, "tag": 30 + i, "payload": payload, "faces": [0, i + 1], "vertices": [i, (i + 1) % 4]}
             for i, payload in enumerate(payloads)]
    return {"vertices": [{"tag": 20 + i, "xyz": list(p)} for i, p in enumerate(points)],
            "faces": [face], "edges": edges}


def _cone():
    angle = math.pi / 4
    x, y, z = np.eye(3)
    center = [0, 0, 2]
    raw = bytes.fromhex("b20329b805") + pack("<23d", *center, *x, *y, *z, angle, 1, 0, math.pi / 2,
                                            -1, 0, 1, 1, 0, -math.pi, math.pi)
    cone = {"kind": "cone", "origin": _xyz(z), "axis": _xyz(z), "ref_direction": _xyz(x),
            "half_angle": float(np.float32(angle)), "radius": 0, "ratio": 1}
    face = {"tag": 10, "payload": (b"34" + pack(">6f", *z, 0, 0, angle)).hex()}
    points = [[1, 0, 2], [0, 1, 2], [0, .5, 1.5], [.5, 0, 1.5]]
    graph = _loop(points, face, [(b"37" + pack(">4f", *center, 1)).hex(), "3336", "", "3336"])
    return _model([cone], raw), graph


def test_native_cone_needs_an_apex_an_oriented_frame_and_its_rim():
    model, graph = _cone()
    surfaces, proof = prefer_native_cones(model, graph)
    assert surfaces[0]["half_angle"] == math.pi / 4
    assert proof["frames"][0]["rim_edge"] == 0
    assert proof["frames"][0]["max_corner_error_mm"] < 1e-12
    assert model["geometry"]["surfaces"][0]["geometry"]["value"]["half_angle"] != math.pi / 4
    model["native"]["catia"]["finjpl_segments"].clear()
    assert not prefer_native_cones(model, graph)[0]


@pytest.mark.parametrize("fault", ["duplicate", "truncated", "bad_length", "corner", "rim", "frame", "slant", "duplicate_rim"])
def test_native_cone_rejects_conflicting_anchors(fault):
    model, graph = _cone()
    blocks = model["native"]["catia"]["finjpl_segments"]
    block = blocks[0]
    if fault == "duplicate":
        blocks.append(block)
    elif fault == "truncated":
        block["data"] = block["data"][:-2]
        block["byte_len"] -= 1
    elif fault == "bad_length":
        block["byte_len"] += 1
    elif fault == "corner":
        graph["vertices"][1]["xyz"][0] += .1
    elif fault == "rim":
        graph["edges"][0]["payload"] = (b"37" + pack(">4f", 0, 0, 2.1, 1)).hex()
    elif fault == "duplicate_rim":
        graph["edges"][1]["payload"] = graph["edges"][0]["payload"]
    else:
        raw = bytearray.fromhex(block["data"])
        i = 3 if fault == "frame" else 16
        raw[5 + 8*i:13 + 8*i] = pack("<d", -1 if fault == "frame" else -.1)
        block["data"] = raw.hex()
    with pytest.raises(ValueError):
        prefer_native_cones(model, graph)


def _native_section(reverse=False):
    origin = np.zeros(3)
    x, y, z = np.array([.8, 0., -.6]), np.array([0., 1., 0.]), np.array([.6, 0., .8])
    raw = bytes.fromhex("b203287205") + pack("<3dB10dBd", *origin, 2, x[0], x[2], *y, 1, 0, 1, -3, 3, 3, 0)
    axis_x = float(np.float32(.6))
    axis_z = math.sqrt(1 - axis_x**2)
    cylinder = {"kind": "cylinder", "origin": _xyz(origin), "axis": _xyz([axis_x, 0, axis_z]),
                "ref_direction": _xyz([axis_z, 0, -axis_x]), "radius": 1}
    face = {"tag": 10, "payload": (b"33" + pack(">6f", 0, 0, 0, .6, 0, 1)).hex()}
    t = np.array([0., .5, 1.])
    radial = np.cos(t[:, None]) * x + np.sin(t[:, None]) * y
    cut = radial + .75 * np.cos(t[:, None]) * z
    cut[:, 2] = 0.
    center = -2 * z
    arc = center + radial[::-1]
    points = np.float32([cut[0], cut[-1], arc[0], arc[-1]]).astype(float)
    graph = _loop(points, face, ["", "3336", (b"37" + pack(">4f", *center, 1)).hex(), "3336"])
    surfaces = [cylinder]
    for i, normal in enumerate(([0, 0, 1], radial[-1], None, radial[0]), 1):
        if normal is None:
            surfaces.append({"kind": "sphere", "center": _xyz(center), "radius": 1})
            graph["faces"].append({"tag": 10+i, "payload": (b"35" + pack(">4f", *center, 1)).hex()})
        else:
            surfaces.append({"kind": "plane", "normal": _xyz(normal), "origin": _xyz(points[i % 4])})
            graph["faces"].append({"tag": 10+i, "payload": "3332", "mesh_plane_normal": list(normal)})
    model = _model(surfaces, raw)
    circle = {"kind": "circle", "center": _xyz(np.float32(center)), "axis": _xyz(z), "ref_direction": _xyz(x), "radius": 1}
    model["geometry"].update(points=[_row("vertex", 20 + i, p) for i, p in enumerate(points)],
                             curves=[_row("edge-support", 32, circle)])
    samples = np.float32(np.vstack((cut, points[1:3], arc, points[[3, 0]]))).astype(float)
    arrays = {"points": points, "xyz": samples, "line_indices": np.arange(10), "line_offsets": np.array([0, 3, 5, 8, 10])}
    direction = -1 if reverse else 1
    t = t[::direction]
    shared = {"degree": 5, "extrapolation_sites": 0, "range": [0., 1.], "knots": [0., .5, 1.]}
    velocity = np.c_[-1.25 * np.sin(t), np.cos(t)]
    model["native"]["catia"]["consolidated_pcurves"] = [
        {**shared, "id": "uv", "points": np.c_[t, .75 * np.cos(t)].tolist(),
         "first_derivatives": (direction * np.c_[np.ones(3), -.75 * np.sin(t)]).tolist()},
        {**shared, "id": "xy", "points": cut[::direction, :2].tolist(),
         "first_derivatives": (direction * velocity).tolist()},
    ]
    return model, graph, arrays


@pytest.mark.parametrize("reverse", [True, False])
def test_verified_plane_and_cylinder_maps_set_exact_ellipse_and_bounds(reverse):
    model, graph, arrays = _native_section(reverse)
    recovered, proof = prefer_native_cylinders(model, graph)
    row, = proof["frames"]
    assert row["reversed"] is reverse and row["plane_pcurve"] == "xy" and row["cylinder_pcurve"] == "uv"
    assert row["edge"] == 0 and row["face"] == 0 and row["max_station_error_mm"] < 1e-12
    assert recovered[0]["axis"]["x"] == .6
    curves, _ = recover_cgr_edges(model, graph, arrays, native_cylinders=recovered)
    ellipse, params = curves[0]
    assert ellipse["major_radius"] == 1.25
    assert params == pytest.approx([0, 1], abs=1e-12)
    unchanged, _ = recover_cgr_edges(model, graph, arrays)
    assert unchanged[0][0]["major_radius"] != ellipse["major_radius"]


@pytest.mark.parametrize("fault", [
    "interior_point", "tangent", "no_map", "wrong_knots", "wrong_order", "axis", "unknown_layout", "marker",
])
def test_cylinder_never_upgrades_without_two_independent_station_maps(fault):
    model, graph, _ = _native_section()
    native = model["native"]["catia"]
    uv, xy = native["consolidated_pcurves"]
    if fault == "interior_point":
        uv["points"][1][0] += .01
    elif fault == "tangent":
        xy["first_derivatives"][1][0] += .01
    elif fault == "no_map":
        native["consolidated_pcurves"].pop()
    elif fault == "wrong_knots":
        uv["knots"] = [0., .4, 1.]
    elif fault == "wrong_order":
        xy["points"].reverse()
    else:
        block = native["finjpl_segments"][0]
        raw = bytearray.fromhex(block["data"])
        if fault == "axis":
            raw[30:46] = pack("<2d", .6, -.8)
        elif fault == "unknown_layout":
            raw[29] = 1
        else:
            raw[3] = 0
        block["data"] = raw.hex()
    assert not prefer_native_cylinders(model, graph)[0]


@pytest.mark.parametrize("fault", [
    "ambiguous_map", "duplicate_frame", "sphere", "rim", "forged_override", "corner", "bad_vertex", "bad_edge",
    "nonfinite_offset", "nonfinite_tangent",
])
def test_cylinder_conflict_fails_closed(fault):
    model, graph, arrays = _native_section()
    native = model["native"]["catia"]
    if fault == "forged_override":
        recovered, _ = prefer_native_cylinders(model, graph)
        recovered[0]["radius"] += 1e-9
        with pytest.raises(ValueError):
            recover_cgr_edges(model, graph, arrays, native_cylinders=recovered)
        return
    if fault == "ambiguous_map":
        curves = native["consolidated_pcurves"]
        curves.append({**curves[0], "id": "another"})
    elif fault == "duplicate_frame":
        native["finjpl_segments"].append(native["finjpl_segments"][0])
    elif fault == "sphere":
        model["geometry"]["surfaces"][3]["geometry"]["value"]["center"]["x"] += 1e-8
    elif fault == "rim":
        graph["edges"][2]["payload"] = (b"37" + pack(">4f", -1.2, 0, -1.6, 1.5)).hex()
    elif fault == "corner":
        graph["vertices"][2]["xyz"][0] += .1
    elif fault == "bad_vertex":
        graph["faces"][0]["outward_loops"][0][0][0] = -4
    elif fault == "bad_edge":
        graph["faces"][0]["outward_loops"][0][0][2] = -4
    elif fault == "nonfinite_offset":
        native["finjpl_segments"][0]["byte_offset"] = np.inf
    elif fault == "nonfinite_tangent":
        native["consolidated_pcurves"][0]["first_derivatives"][0][1] = np.nan
    with pytest.raises(ValueError):
        prefer_native_cylinders(model, graph)
