"""Independently generated, signed circular profiles and CADIR witnesses."""

from collections import Counter
import math

import numpy as np
import pytest

from cad_skill_core.modeling3d import catia_revolution as revolution


def _example():
    # A signed meridian between the upper part of a torus and a sphere.
    a, b = math.tau - math.pi / 3, math.tau + math.pi / 4
    gap = 2. ** -18
    base = 6 * math.sin(a) + 8 - .25
    top = 6 * math.sin(b) + 8
    major = 6 * math.cos(a) - 2 + gap
    radius = (6 * math.cos(b) - 2 + gap) / math.cos(math.pi / 3)
    center = top - radius * math.sin(math.pi / 3)
    basis = dict(direction_x=[1, 0, 0], direction_y=[0, 1, 0], axis=[0, 0, 1])
    t = dict(basis, center=[0, 0, base], major_radius=major, minor_radius=.25,
             major_angular_range=[0., math.tau], minor_angular_range=[math.pi / 2, math.pi])
    s = dict(basis, center=[0, 0, center], radius=radius, azimuth_range=[0., math.tau],
             latitude_range=[math.pi / 3, math.pi / 2])
    arc = dict(center_pair=[-2., 8.], radius=6., range=[6 * a, 6 * b], layout=52, full_circle=False)
    # Store a conservative bound for the two trigonometric evaluations.
    # Sewing requires a strict inequality even for exactly representable gaps.
    recorded = gap + 8 * math.ulp(top)
    links = [dict(data=dict(kind="domain24", target_range=[0., r * math.tau],
                            source=dict(kind="affine", offset=0., scale=r, range=[0., math.tau]),
                            accuracy=dict(closure="repeated", signed=recorded))) for r in (major, radius)]
    params = [dict(payload=dict(kind="three_scalars", values=[v, 0., math.pi])) for v in arc["range"]]
    native = dict(consolidated_tori=[t], consolidated_spheres=[s], consolidated_circles=[arc],
                  consolidated_parameter_points=params, consolidated_domain_relations=links)
    frame = dict(axis=dict(x=0, y=0, z=1), ref_direction=dict(x=1, y=0, z=0))
    return native, dict(torus=dict(frame, center=dict(x=0, y=0, z=base), major_radius=major, minor_radius=.25),
                        sphere=dict(frame, center=dict(x=0, y=0, z=center), radius=radius))


@pytest.mark.parametrize("defect", ["duplicate", "gap", "missing_station", "wrong_axis", "scale", "cross_axis"])
def test_reject_unbound_or_ambiguous_meridian(defect):
    native, surfaces = _example()
    circles = native["consolidated_circles"]
    if defect == "duplicate":
        circles.append(circles[0].copy())
    elif defect == "gap":
        native["consolidated_domain_relations"][0]["data"]["accuracy"]["signed"] *= 2
    elif defect == "missing_station":
        native["consolidated_parameter_points"].pop()
    elif defect == "wrong_axis":
        native["consolidated_spheres"][0]["axis"] = [0, 0, -1]
    elif defect == "scale":
        native["consolidated_domain_relations"][0]["data"]["source"]["scale"] *= 2
    else:
        circles[0]["center_pair"][0] = -5.
    with pytest.raises(ValueError):
        revolution._profile(native, surfaces)


def test_sew_only_the_proven_pair_and_write_without_overwriting(tmp_path):
    pytest.importorskip("OCP")
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakeWire
    from OCP.BRepBuilderAPI import BRepBuilderAPI_Sewing
    from OCP.Geom import Geom_SphericalSurface, Geom_ToroidalSurface
    from OCP.gp import gp_Ax2, gp_Ax3, gp_Circ, gp_Dir, gp_Pnt
    from cad_skill_core.modeling3d.catia_input import _solid_evidence

    native, surfaces = _example()
    arc, angles, radial, z, contacts, endpoints, gaps = revolution._profile(native, surfaces)
    assert len(contacts) == len(endpoints) == 2 and np.min(gaps) > 0
    t, s = native["consolidated_tori"][0], native["consolidated_spheres"][0]
    axis = gp_Dir(*z)
    base = gp_Ax2(gp_Pnt(*t["center"]), axis, gp_Dir(*radial))
    torus = Geom_ToroidalSurface(gp_Ax3(base), t["major_radius"], t["minor_radius"])
    sphere = Geom_SphericalSurface(gp_Ax3(gp_Pnt(*s["center"]), axis, gp_Dir(*radial)), s["radius"])
    disk = gp_Circ(base, t["major_radius"] + t["minor_radius"])
    source = BRepBuilderAPI_Sewing()
    wire = BRepBuilderAPI_MakeWire()
    boundary = Counter()
    for lo, hi in [(0., math.pi), (math.pi, math.tau)]:
        source.Add(BRepBuilderAPI_MakeFace(torus, lo, hi, 0., math.pi / 2, 1e-7).Face())
        source.Add(BRepBuilderAPI_MakeFace(sphere, lo, hi, *s["latitude_range"], 1e-7).Face())
        wire.Add(BRepBuilderAPI_MakeEdge(disk, lo, hi).Edge())
        for radius, level in contacts:
            boundary[(0., 0., level), radius, lo, hi] += 1
    source.Add(BRepBuilderAPI_MakeFace(wire.Wire()).Face())
    source.Perform()
    sheet = source.SewedShape()
    with pytest.raises(ValueError):
        revolution._stitch(sheet, 7, Counter(), arc, angles, radial, z, max(gaps))
    solid = revolution._stitch(sheet, 7, boundary, arc, angles, radial, z, max(gaps))
    target = tmp_path / "recovered.step"
    assert revolution._write(sheet, solid, target, 0) == 0
    report = _solid_evidence(target, {"reported_face_count": 7, "reported_body_count": 1})
    assert report["self_intersection_check"] == "passed"
    original = target.read_bytes()
    with pytest.raises(FileExistsError):
        revolution._write(sheet, solid, target, 0)
    assert original == target.read_bytes()


def test_auxiliary_edge_remains_in_one_part_without_spurious_assembly(tmp_path):
    pytest.importorskip("OCP")
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from cad_skill_core.modeling3d.catia_input import _solid_evidence
    from cad_skill_core.modeling3d.projected_assembly import inspect_projected_assembly

    edge = BRepBuilderAPI_MakeEdge(gp_Pnt(0., 0., 5.), gp_Pnt(2., 1., 6.)).Edge()
    solid = BRepPrimAPI_MakeBox(2., 3., 4.).Shape()
    path = tmp_path / "part.step"
    with pytest.raises(ValueError):
        revolution._write(edge, solid, path, 0)
    assert not path.exists()
    assert revolution._write(edge, solid, path, 1) == 1
    assert b"USAGE_OCCURRENCE" not in path.read_bytes()
    assert inspect_projected_assembly(path) is None
    info = _solid_evidence(path)
    assert info["solid_count"] == 1 and info["face_count"] == 6
    assert info["volume_mm3"] == pytest.approx(24.)
