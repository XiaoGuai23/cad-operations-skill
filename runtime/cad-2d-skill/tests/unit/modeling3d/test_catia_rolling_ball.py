"""Tests for station data, native limits, ambiguity and atomic rollback."""

from copy import deepcopy
import math
import struct

import numpy as np
import pytest

from cad_skill_core.modeling3d.catia_rolling_ball import (
    _Jet, _check_diagnostics, _fit_curve, _lift_curve, _trim_matches, recover_rolling_balls,
)


def _point(x, y, z):
    return dict(x=x, y=y, z=z)


def _bits(x):
    return struct.unpack("<Q", struct.pack("<d", x))[0]


def _jet_record():
    # Unit quarter-circle swept in Z. Constant centre velocity, no acceleration.
    sites = []
    for i in range(2):
        s = {"first_limit": _point(1, 0, i), "second_limit": _point(0, 1, i),
             "center": _point(0, 0, i), "angle": math.pi / 2}
        for key, z in (("first_derivative", 1), ("second_derivative", 0)):
            s[key] = {k: _point(0, 0, z) for k in ("first_limit", "second_limit", "center")}
            s[key]["angle"] = 0
        sites.append({"knot": float(i), "multiplicity": 6, "site": s})
    frame = [0., 1., 1., 0., 0., 0., 1., 0., 0., 0., 0., math.pi / 2,
             1., 0., 1., 0., 1., 1., 0., 0., 1., math.pi / 2]
    frame += [0., 0., 1., 0., 0., 1., 0., 0., 1., 0.] * 2 + [0.] * 20
    packet = {
        "site_count": 2, "scalar_jet": {"kind": "absent"}, "reference_scalar_bits": _bits(1.),
        "reference_scalar_repeat_bits": _bits(1.), "current_u_bits": [0, _bits(1.)],
        "current_v_bits": [0, _bits(1.)],
        "frame": {"byte_offset": 123, "payload": (bytes(4) + struct.pack("<62d", *frame)).hex()},
    }
    return {"kind": "rolling_ball_jet", "degree": 5, "stations": sites}, packet


def _limits():
    records = {}
    for i in range(2):
        value = {"kind": "nurbs", "degree": 5, "periodic": False, "knots": [0.] * 6 + [1.] * 6,
                 "poles": {"kind": "polynomial", "points": [_point(1-i, i, z) for z in (0., .2, .4, .6, .8, 1.)]}}
        for key in (f"catia:rolling-ball:limit#123:{i}", f"catia:standard:curve#{i}"):
            records[key] = {"id": key, "geometry": {"value": deepcopy(value)}}
    return records


def test_independent_limits_and_arc_geometry_match_the_fitted_patch():
    jet = _Jet(*_jet_record())
    assert jet.limits(_limits()) == {"catia:standard:curve#0", "catia:standard:curve#1"}
    quarter = jet.evaluate(np.array([[0., 0.], [.5, .5], [1., 1.]]))
    np.testing.assert_allclose(quarter, [[1., 0., 0.], [math.sqrt(.5), math.sqrt(.5), .5], [0., 1., 1.]], atol=1e-12)
    surface, error = jet.surface()
    assert error < 2e-7 and surface["kind"] == "nurbs"
    assert len(surface["poles"]["rows"]) == 11


@pytest.mark.parametrize("fault", ["radius", "station", "payload", "angle", "limit", "duplicate", "knots"])
def test_missing_or_conflicting_native_evidence_fails(fault):
    definition, packet = _jet_record()
    curves = _limits()
    if fault == "radius":
        packet["reference_scalar_bits"] = _bits(2.)
    elif fault == "station":
        definition["stations"][0]["site"]["first_derivative"]["center"]["x"] = .0001
    elif fault == "payload":
        packet["frame"]["payload"] = "ff" * 512
    elif fault == "angle":
        definition["stations"][1]["site"]["angle"] += math.pi
    elif fault == "limit":
        curves["catia:standard:curve#0"]["geometry"]["value"]["poles"]["points"][0]["x"] += 1e-10
    elif fault == "duplicate":
        curves["catia:standard:curve#2"] = curves["catia:standard:curve#0"]
    else:
        packet["current_u_bits"][-1] = _bits(3.)
    with pytest.raises(ValueError):
        _Jet(definition, packet).limits(curves)


def test_quintic_native_trim_reverses_without_moving_vertices():
    jet = _Jet(*_jet_record())
    torus = {"kind": "torus", "major_radius": 2., "minor_radius": 1., "center": _point(0, 0, 0),
             "axis": _point(0, 0, 1), "ref_direction": _point(1, 0, 0)}
    trim = {"id": "p", "family": "b", "degree": 5, "extrapolation_sites": 0, "knots": [0., 1.],
            "range": [0., 1.], "points": [[0., 0.], [0., 1.]],
            "first_derivatives": [[0., 1.]] * 2, "second_derivatives": [[0., 0.]] * 2}
    target = np.array([[0., 1., 0.], [1., 0., 0.]])
    match, = _trim_matches([trim], jet, torus, target)
    assert match[1]
    cuts, evaluate = _lift_curve(match, jet, torus)
    np.testing.assert_allclose(evaluate(np.array([0., 1.])), target, atol=1e-12)
    assert _fit_curve(cuts, evaluate)[1] <= 2e-7
    torus["minor_radius"] = .99
    with pytest.raises(ValueError):
        list(_trim_matches([trim], jet, torus, target))


def test_all_diagnostic_ids_are_bound_and_truncated_summary_is_counted():
    surfaces = {"s": {"source_object": {"object_id": "cgm-carrier:00004f"}}}
    boundary = {f"n{i}" for i in range(9)}
    summary = ("The transferred model retains 9 unresolved curve carriers and 1 unresolved surface carriers "
               "without exact procedural constructions. Curve carriers: n0, n1, n2, n3, n4, n5, n6, n7 and 1 more. "
               "Surface carriers: s.")
    detail = ("Left standard face carrier 0x4f unknown because its class-0x5f record is a compact face node "
              "or failed counted-owner validation.")
    code = {"code": "geometry.unresolved-carriers", "namespace": "catia", "kind": "geometry_not_transferred"}
    losses = [{"severity": "blocking", "message": msg, "code": {"value": code}} for msg in (summary, detail)]
    report = {"decode_report": {"losses": losses}}
    _check_diagnostics(report, surfaces, boundary)
    with pytest.raises(ValueError):
        _check_diagnostics(report, surfaces, boundary | {"n9"})
    losses[1]["message"] = detail.replace("0x4f", "0x51")
    with pytest.raises(ValueError):
        _check_diagnostics(report, surfaces, boundary)


def test_incomplete_native_payload_cannot_change_geometry():
    model = {"geometry": {"procedural_surfaces": [_jet_record()[0]]},
             "native": {"catia": {"consolidated_rolling_ball_continuations": []}}}
    snapshot = deepcopy(model)
    assert recover_rolling_balls(model, {"check_report": {"entity_counts": {}}}) is None
    assert model == snapshot
