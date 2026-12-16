"""Small analytic intersection fixtures independent of native reader binaries."""

from copy import deepcopy
import math

import numpy as np
import pytest

from cad_skill_core.modeling3d.catia_intersections import (
    _basis, _fit, _intersection, _ring_section, recover_intersections,
)
from cad_skill_core.modeling3d.catia_topology import NativeTopology, xyz


def _p(x=0, y=0, z=0):
    return dict(x=x, y=y, z=z)


def _native():
    # Two halves of a vertical cylinder, closed by a flat bottom and
    # trimmed at z = sqrt(4**2 - y**2) by a horizontal cylinder.
    points = {"a": _p(2), "b": _p(-2), "c": _p(2, 0, 4), "d": _p(-2, 0, 4)}
    vertical = dict(kind="cylinder", origin=_p(), radius=2, axis=_p(z=1), ref_direction=_p(1))
    horizontal = dict(kind="cylinder", origin=_p(), radius=4, axis=_p(1), ref_direction=_p(y=1))
    surfaces = {"left": vertical, "right": vertical, "top": horizontal,
                "base": dict(kind="plane", normal=_p(z=-1), origin=_p())}
    unknown = dict(kind="unknown", record="catia:payload:unknown#brep-stream")
    circle = dict(kind="circle", center=_p(), radius=2, axis=_p(z=1), ref_direction=_p(1))
    declarations = {
        "a": ("ab", circle, [0, math.pi]),
        "b": ("ba", circle, [math.pi, math.tau]),
        "x": ("ac", dict(kind="line"), [0, 4]),
        "y": ("bd", dict(kind="line"), [0, 4]),
        "c": ("cd", unknown, [0, 1]),
        "d": ("dc", unknown, [0, 1]),
    }
    geo = {
        "bodies": [dict(id="body", kind="solid")],
        "regions": [dict(id="region", body="body", shells=["shell"])],
        "shells": [dict(id="shell", region="region")],
        "points": [dict(id=k, position=v) for k, v in points.items()],
        "vertices": [dict(id=k, point=k) for k in points],
        "surfaces": [dict(id=k, geometry=dict(kind="solved", value=v)) for k, v in surfaces.items()],
        "curves": [dict(id=k, geometry=dict(kind="solved", value=v)) for k, (_, v, _) in declarations.items()],
        "edges": [dict(id=k, ends=dict(start=pair[0], end=pair[1]), carrier=dict(curve=k, param_range=interval))
                  for k, (pair, _, interval) in declarations.items()],
        "faces": [], "loops": [], "coedges": [], "procedural_curves": [],
    }
    rings = dict(left="ayCX", right="bxDY", top="cd", base="BA")
    for name, chars in rings.items():
        geo["faces"].append(dict(id=name, surface=name, shell="shell", sense="forward",
                                 loops=dict(kind="classified", outer=name, inner=[])))
        geo["loops"].append(dict(id=name, face=name, boundary=dict(kind="ring", coedges=list(chars))))
        for char in chars:
            geo["coedges"].append(dict(id=char, owner_loop=name, edge=char.lower(), radial_next=char.swapcase(),
                                       sense="forward" if char.islower() else "reversed"))
    for edge, side in zip("cd", ("left", "right")):
        proc = dict(kind="intersection", context=dict(
            sides=[dict(surface=side), dict(surface="top")], parameter_range=[0, 1],
        ))
        geo["procedural_curves"].append(dict(curve=edge, definition=proc))
    return dict(
        geometry=geo, ir_version="11", scope=dict(model=True), fragment=False,
        units=dict(length="millimeter", angle="radian"),
        source=dict(identity=dict(dialects=dict(primary=dict(dialect="catia:standard-nested",
                                                             admission=dict(kind="admitted"))))),
    )


def _topo(m):
    return NativeTopology(m, {k: len(v) for k, v in m["geometry"].items()})


def _solve(m):
    return recover_intersections(_topo(m), m["geometry"]["procedural_curves"])


@pytest.mark.parametrize("reverse", [True, False])
def test_native_seam_direction_binds_both_cylinder_halves_and_preserves_topology(reverse):
    m = _native()
    geo = m["geometry"]
    if reverse:
        for face in geo["faces"]:
            face["sense"] = "reversed"
    before = deepcopy(geo)
    proof = _solve(m)
    assert proof["surface_pairs"] == {"cylinder-cylinder": 2}
    assert proof["sampled_fit_max_mm"] < 2e-7 and proof["endpoint_max_mm"] < 1e-9
    assert proof["native_trim_tolerance_used"] == 0
    for key in geo.keys() - {"curves"}:
        assert geo[key] == before[key]
    assert geo["curves"][:4] == before["curves"][:4]
    for entry, sign in zip(geo["curves"][4:], (1, -1)):
        curve = entry["geometry"]["value"]
        t = np.linspace(0, 1, 2004)
        controls = np.array([xyz(p) for p in curve["poles"]["points"]])
        samples = _basis(t, np.array(curve["knots"])) @ controls
        x, y, z = samples.T
        assert min(sign * y) > -1e-9 and min(z) > 3
        assert np.max(abs(np.hypot(x, y) - 2)) < 2e-7
        assert np.max(abs(np.hypot(y, z) - 4)) < 2e-7


@pytest.mark.parametrize("mutate", [
    lambda m: m["units"].update(length="inch"),
    lambda m: m.update(fragment=True),
    lambda m: m["geometry"]["bodies"][0].update(kind="sheet"),
    lambda m: m["geometry"]["shells"][0].update(region="other"),
    lambda m: m["geometry"]["loops"][1]["boundary"]["coedges"].reverse(),
    lambda m: m["geometry"]["coedges"][0].update(radial_next="a"),
    lambda m: m["geometry"]["coedges"][-1].update(sense="forward"),
    lambda m: m["geometry"]["edges"][-1]["carrier"].update(curve="c"),
    lambda m: m["geometry"]["points"][-1]["position"].update(z=4.001),
    lambda m: m["geometry"]["surfaces"][2]["geometry"]["value"].update(radius=0.1),
    lambda m: m["geometry"]["surfaces"][2]["geometry"]["value"].update(radius=5),
    lambda m: m["geometry"]["surfaces"][2]["geometry"]["value"]["axis"].update(z=0.001),
    lambda m: m["geometry"]["procedural_curves"][-1]["definition"]["context"].update(parameter_range=[1, 2]),
    lambda m: m["geometry"]["procedural_curves"][-1]["definition"]["context"]["sides"][0].update(surface="left"),
    lambda m: m["geometry"]["curves"][0]["geometry"]["value"].update(radius=10),
])
def test_ambiguous_or_corrupt_reconstruction_does_not_apply_partial_curves(mutate):
    m = deepcopy(_native())
    mutate(m)
    snapshot = deepcopy(m)
    with pytest.raises((KeyError, ValueError)):
        _solve(m)
    assert m == snapshot


def test_deviation_from_native_trim_never_exceeds_absolute_limit():
    m = _native()
    m["geometry"]["points"][2]["position"]["z"] += 0.00015
    with pytest.raises(ValueError):
        _solve(m)
    report = recover_intersections(_topo(m), m["geometry"]["procedural_curves"], {"c": 0.0003, "d": 0.0003})
    assert report["native_trim_tolerance_used"] == 2
    m = _native()
    m["geometry"]["points"][2]["position"]["z"] += 0.00021
    with pytest.raises(ValueError):
        recover_intersections(_topo(m), m["geometry"]["procedural_curves"], {"c": 100, "d": 100})


def test_equatorial_torus_ends_need_a_signed_uv_witness():
    torus = dict(kind="torus", center=_p(), axis=_p(z=1), major_radius=4., minor_radius=2.)
    plane = dict(kind="plane", normal=_p(1), origin=_p(5))
    pts = np.array([[5., -math.sqrt(11), 0], [5., math.sqrt(11), 0]])
    with pytest.raises(ValueError):
        _ring_section(torus, plane, pts, None)
    upper = np.array([pts[0], [5, 0, math.sqrt(3)], pts[1]])
    section = _ring_section(torus, plane, pts, upper)
    line = section(np.linspace(0, 1, 129))
    assert line[64] == pytest.approx(upper[1])
    assert line[[0, -1]] == pytest.approx(pts)
    assert np.all(line[:, 2] >= 0)
    with pytest.raises(ValueError):
        _ring_section(torus, plane, pts, np.array([[5., 0, 1], [5., 1, -1]]))


def test_fit_refuses_discontinuities_and_checks_the_trim_parameter_domain():
    line = lambda t: np.stack([t, t, t], axis=1)
    spline, error = _fit(line, [2.2, 8.4])
    assert spline["knots"][:6] == [2.2] * 6 and spline["knots"][-6:] == [8.4] * 6
    assert error < 1e-10
    with pytest.raises(ValueError):
        _fit(lambda t: np.round(line(t)), [0., 1.])
    with pytest.raises(ValueError):
        _fit(line, [1., 0.])


def test_cylinder_sphere_branch_cannot_jump_through_the_sphere():
    def lines(t):
        centers = np.stack([np.cos(t), np.sin(t), 0*t], axis=1)
        return centers, np.broadcast_to([0., 0., 1.], centers.shape)

    sphere = dict(kind="sphere", center=_p(), radius=math.sqrt(2))
    pts = lines(np.array([0., 1.]))[0]
    pts[:, 2] = [1, -1]
    with pytest.raises(ValueError):
        _intersection(lines, sphere, pts, 1e-6)
    pts[:, 2] = 1
    section = _intersection(lines, sphere, pts, 1e-6)
    assert np.allclose(section(np.linspace(0, 1, 50))[:, 2], 1)
