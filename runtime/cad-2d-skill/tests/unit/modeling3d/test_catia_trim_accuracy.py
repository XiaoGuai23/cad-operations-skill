"""Geometric and binary counterexamples for local cylinder trim evidence."""

from copy import deepcopy
import math
import struct

import numpy as np
import pytest

from cad_skill_core.modeling3d.catia_topology import NativeTopology
from cad_skill_core.modeling3d.catia_trim_accuracy import native_trim_limits


def _cylinder(x, radius, axis, ref):
    return {"kind": "cylinder", "axis": dict(zip("xyz", axis)), "ref_direction": dict(zip("xyz", ref)),
            "origin": {"x": x, "y": 0., "z": 0.}, "radius": radius}


def _fixtures(*, off_surface=False):
    """Two translated intersections with an identical chart in local coordinates."""
    native = {"consolidated_domain_relations": [], "consolidated_pcurves": []}
    buf = bytearray(b"FINJPL  \x01\x01\x00\x01")
    # Only populate the local graph consumed by the trim proof. The actual
    # NativeTopology constructor checks the complete shell separately.
    topo = NativeTopology.__new__(NativeTopology)
    topo.edges, topo.curves, topo.sides, topo.vertices, topo.surfaces = {}, {}, {}, {}, {}
    for i, (key, upper, tol) in enumerate((("a", 1., 0.0006), ("b", 1.01, 0.0004))):
        x = 5.0 * i
        cylinders = [_cylinder(x, 1., (0, 0, 1), (1, 0, 0)), _cylinder(x, 2., (1, 0, 0), (0, 1, 0))]
        topo.sides[key] = []
        for name, value in zip(("p", "q"), cylinders):
            topo.surfaces[key + name] = {"geometry": {"value": value}}
            topo.sides[key].append(({"surface": key + name}, {}))
        theta = [0., .25, .5]
        points = [[t, math.sqrt(4. - math.sin(t)**2)] for t in theta]
        if off_surface:
            points[1][1] += 0.002
        for end, (t, z) in zip("01", points[::2]):
            topo.vertices[key + end] = np.array([x + math.cos(t), math.sin(t), z])
        topo.edges[key] = {"id": key, "carrier": {"curve": key}, "ends": {"start": key + "0", "end": key + "1"}}
        topo.curves[key] = {"geometry": {"value": {"kind": "unknown"}}}

        derivatives = [[1., 0.], [1., 0.], [1., 0.]]
        knots = [0., upper / 2, upper]
        trim = {"byte_offset": len(buf), "family": "b", "degree": 5, "extrapolation_sites": 0,
                "knots": knots, "points": points, "first_derivatives": derivatives,
                "second_derivatives": derivatives, "range": [0., upper]}
        native["consolidated_pcurves"].append(trim)
        packed = np.array(derivatives, dtype="<f8").T.tobytes()
        buf.extend(b"\xb2\x03\x20\xc1\x15\xb1\x15\x0d\x0c" + struct.pack("<3d", *knots) + b"\x0d\x01"
                   + np.array(points, dtype="<f8").T.tobytes() + packed + b"\x05" + packed
                   + struct.pack("<2d", 0., upper) + b"\x07\0")
        limits = struct.pack("<3d", 0., upper, tol)
        payload = b"\x82\x08\x01\0\x08\x02\0\x0a\x85\x15" + limits + bytes(49) + limits[8:]
        native["consolidated_domain_relations"].append({
            "byte_offset": len(buf), "class": 37, "payload": payload.hex(), "header_token": 5,
            "data": {"kind": "domain25", "selector": 5509, "sites": {"kind": "upper", "parameter": upper},
                     "source": {"kind": "sampled"}, "target_range": [0., upper],
                     "accuracy": {"closure": "fitted", "fit_tolerance": tol, "signed": tol}},
        })
        buf.extend(b"\xb2\x03\x25\x63\x05" + payload)
    native["finjpl_segments"] = [{"byte_offset": 0, "byte_len": len(buf), "data": buf.hex()}]
    return {"native": {"catia": native}}, topo


def test_repeated_cylinders_use_strictest_possible_limit():
    model, topo = _fixtures()
    original = deepcopy(model)
    assert native_trim_limits(model, topo) == {"a": 0.0004, "b": 0.0004}
    assert original == model


@pytest.mark.parametrize("bad", [
    "no_witness", "ambiguous_interval", "reused_record", "wrong_interval", "raw_conflict", "changed_accuracy",
    "changed_point", "different_count", "bad_header", "moved_end", "interior_off_surface", "parallel", "nonfinite",
])
def test_incomplete_or_contradictory_native_fit_evidence_is_rejected(bad):
    model, topo = _fixtures(off_surface=bad == "interior_off_surface")
    native = model["native"]["catia"]
    domains = native["consolidated_domain_relations"]
    curves = native["consolidated_pcurves"]
    segment = native["finjpl_segments"][0]
    if bad == "no_witness":
        curves.pop()
    elif bad == "ambiguous_interval":
        domains.append(deepcopy(domains[0]))
    elif bad == "reused_record":
        curves[0]["byte_offset"] = curves[1]["byte_offset"]
    elif bad == "wrong_interval":
        domains[0]["data"]["target_range"][-1] += 1e-12
    elif bad == "raw_conflict":
        segment["data"] = segment["data"][:-2] + "00"
    elif bad == "changed_accuracy":
        domains[0]["data"]["accuracy"].update(fit_tolerance=.001, signed=.001)
    elif bad == "changed_point":
        curves[0]["points"][0][0] += 1e-9
    elif bad == "different_count":
        topo.edges.pop("b")
    elif bad == "bad_header":
        segment["data"] = "00" + segment["data"][2:]
    elif bad == "moved_end":
        topo.vertices["a0"][2] += 0.0001
    elif bad == "parallel":
        topo.surfaces["bq"]["geometry"]["value"] = _cylinder(5, 2., (0, 0, 1), (1, 0, 0))
    elif bad == "nonfinite":
        domains[1]["data"]["accuracy"].update(fit_tolerance=math.inf, signed=math.inf)
    assert native_trim_limits(model, topo) == {}
