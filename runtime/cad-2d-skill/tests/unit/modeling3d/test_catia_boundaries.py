"""An incomplete CADIR graph must not be elevated to solid by a visible mesh."""

from copy import deepcopy

import numpy as np
import pytest

from cad_skill_core.modeling3d import catia_boundaries as bounds
from cad_skill_core.modeling3d import catia_recovery as recovery


def _case():
    counts = dict(product_definitions=1, occurrences=0, regions=1, bodies=1, shells=1, vertices=3, points=3,
                  edges=0, loops=0, coedges=0, pcurves=0, subds=0, surfaces=1, surfaces_unknown_geometry=1,
                  faces=0, procedural_surfaces=1, curves=1)
    boundary = ("The B-rep boundary graph was not emitted: 1 face outer-bound row(s) in 1 group(s) were detected, "
                "but native edge endpoint sources assign conflicting vertices.")
    unresolved = ("The transferred model retains 0 unresolved curve carriers and 1 unresolved surface carriers "
                  "without exact procedural constructions. Surface carriers: catia:standard:surf#0.")
    carrier = ("Left standard face carrier 0x123456 unknown because its class-0x5f record is a compact face node "
               "or failed counted-owner validation.")

    def loss(code, message, *, export=False):
        kind = "topology_not_transferred" if code.startswith("topology.") else "geometry_not_transferred"
        return dict(code=dict(kind="namespaced", value=dict(namespace="step" if export else "catia",
                                                          kind=kind, code=code)),
                    severity="error" if export else "blocking", message=message)

    decode = [loss("geometry.unresolved-carriers", unresolved), loss(bounds.BOUNDARY_LOSS, boundary),
              loss("geometry.unresolved-carriers", carrier)]
    reason = "region catia:standard:region#unbound-points retained 3 vertices as points after their topology was omitted"
    report = dict(generator=recovery._READER, ir_version="11", check_report=dict(findings=[], entity_counts=counts),
                  decode_report=dict(transfer=dict(geometry_transferred=True), losses=decode),
                  export=dict(census=dict(counts={}), identity=dict(kind="native", target="step:ap214"),
                              losses=[loss(bounds.VERTEX_LOSS, reason, export=True)]))
    return report


def _check(report):
    boundary = []
    unresolved, omissions = recovery._losses(report, boundary=boundary)
    assert omissions == {bounds.VERTEX_LOSS: 1}
    bounds._check_unbound(report)
    geo = dict(surfaces=[dict(id="catia:standard:surf#0", geometry=dict(value=dict(kind="unknown")),
                              source_object=dict(object_id="cgm-carrier:123456"))])
    graph = dict(faces=[{}], edges=[{}])
    bounds._verify_diagnostics(geo, graph, report["check_report"]["entity_counts"], unresolved, boundary)


def test_vertex_only_input_is_never_admitted_by_ordinary_carrier_repair():
    report = _case()
    with pytest.raises(ValueError):
        recovery._losses(report)
    _check(report)


@pytest.mark.parametrize("change", [
    lambda r: r["check_report"]["entity_counts"].update(faces=1),
    lambda r: r["check_report"]["entity_counts"].update(points=4),
    lambda r: r["check_report"]["entity_counts"].update(bodies=True),
    lambda r: r["check_report"]["entity_counts"].update(occurrences=1),
    lambda r: r["check_report"]["entity_counts"].update(subds=1),
    lambda r: r["check_report"]["entity_counts"].update(curves=15001),
    lambda r: r["check_report"]["entity_counts"].update(surfaces_unknown_geometry=2),
    lambda r: r["check_report"]["findings"].append({"severity": "warning"}),
    lambda r: r["export"]["losses"][0].update(message="lost more vertices"),
    lambda r: r["export"]["census"]["counts"].update(OPEN_SHELL=1),
    lambda r: r["export"]["census"]["counts"].update(EDGE_CURVE=1),
    lambda r: r["export"]["identity"].update(kind="converted"),
    lambda r: r["decode_report"]["losses"][1]["code"].update(kind="other"),
    lambda r: r["decode_report"]["losses"][1].update(message="multi-group conflict"),
    lambda r: r["decode_report"]["losses"][2].update(message="wrong tag"),
    lambda r: r["decode_report"]["losses"].append(r["decode_report"]["losses"][2]),
    lambda r: r["decode_report"]["losses"].pop(),
])
def test_wrong_diagnostic_or_partial_original_cannot_be_replaced(change):
    report = _case()
    change(report)
    with pytest.raises(ValueError):
        _check(report)


def _points():
    return dict(bodies=[dict(id="catia:standard:body#unbound-points", kind="wire")],
                regions=[dict(id="catia:standard:region#unbound-points", body="catia:standard:body#unbound-points",
                              shells=["catia:standard:shell#unbound-points"])],
                shells=[dict(id="catia:standard:shell#unbound-points", region="catia:standard:region#unbound-points",
                             members=[dict(id=k, kind="free_vertex") for k in "abcd"])],
                vertices=[dict(id=k, point=k+"p") for k in "abcd"],
                points=[dict(id=k+"p", source_object=dict(format="catia", instance_path=[],
                                                          object_id=f"cgm-vertex:{i:06x}"))
                        for i, k in enumerate("abcd")])


@pytest.mark.parametrize("edit", [
    lambda geo: geo["vertices"][0].update(point="bp"),
    lambda geo: geo["shells"][0]["members"][0].update(kind="free_edge"),
    lambda geo: geo["shells"][0]["members"].pop(),
    lambda geo: geo["shells"][0]["members"].append(dict(id="a", kind="free_vertex")),
    lambda geo: geo["bodies"][0].update(kind="sheet"),
    lambda geo: geo["points"][0]["source_object"].update(instance_path=["nested"]),
])
def test_independent_vertex_identity_is_bijective(edit):
    geo = _points()
    graph = dict(vertices=[dict(tag=v) for v in (2, 1, 3, 0)])
    assert bounds._original_vertices(geo, graph)[0] == list("cbda")
    edit(geo)
    with pytest.raises(ValueError):
        bounds._original_vertices(geo, graph)


def test_precision_refinement_is_fully_bound_to_source_endpoints():
    uv = [[-321.123456, 6.85], [72.99, 7.0]]
    ends = np.float32(uv[::-1]).astype(float)
    native = dict(consolidated_pcurves=[dict(id="plane", points=uv)])
    graph = dict(vertices=[dict(tag=i, xyz=[*xy, 2.]) for i, xy in enumerate(ends)], edges=[dict(vertices=[0, 1])])
    pts = {i: dict(position=dict(zip("xyz", v["xyz"]))) for i, v in enumerate(graph["vertices"])}
    frame = dict(plane_pcurve="plane", reversed=True, edge=0)
    result = bounds._refine_vertices(native, graph, pts, [frame])
    assert result["checked_vertices"] == 2 and 0 < result["max_binary32_delta_mm"] < 1e-4
    assert pts[1]["position"] == dict(x=uv[0][0], y=uv[0][1], z=2.)
    with pytest.raises(ValueError):
        bounds._refine_vertices(native, graph, pts, [dict(frame, reversed=False)])
    native["consolidated_pcurves"][0]["points"][1][0] += 1e-4
    with pytest.raises(ValueError):
        bounds._refine_vertices(native, graph, pts, [frame])


def test_orientation_requires_consistent_signed_triangle_area():
    surf = dict(kind="plane", normal=dict(x=0., y=0., z=1.))
    tri = np.eye(3)
    tri[2, 2] = 0.
    assert bounds._normal_sense(surf, np.array([tri]))
    assert not bounds._normal_sense(surf, np.array([tri[::-1]]))
    with pytest.raises(ValueError):
        bounds._normal_sense(surf, np.array([tri, tri[::-1]]))
    with pytest.raises(ValueError):
        bounds._normal_sense(surf, np.zeros((1, 3, 3)))


def test_spherical_poles_avoid_patch_without_moving_geometry():
    surf = dict(kind="sphere", center=dict(x=0., y=0., z=0.), axis=dict(x=0., y=0., z=1.),
                ref_direction=dict(x=1., y=0., z=0.), radius=5.)
    graph = dict(vertices=[dict(xyz=p) for p in ([3., 0., 4.], [3., 0., -4.], [4., 3., 0.])])
    face = dict(outward_loops=[[[0, 1, 0], [1, 2, 1], [2, 0, 2]]])
    saved = deepcopy(graph)
    bounds._sphere_frame(surf, face, graph)
    assert saved == graph and surf["radius"] == 5. and surf["center"] == dict(x=0., y=0., z=0.)
    assert bounds.frame(surf)[0, 0] < 0
    graph["vertices"][2]["xyz"] = [-5., 0., 0.]
    with pytest.raises(ValueError):
        bounds._sphere_frame(surf, face, graph)


@pytest.mark.parametrize("change", [
    {"volume_mm3": 0.}, {"volume_mm3": 99.}, {"surface_mm2": 101.}, {"solid_count": 2},
    {"bbox_mm": [0., 0., 0., 1., 1., 1.041]}, {"bbox_mm": [float("nan")] * 6}, {"surface_mm2": float("nan")},
])
def test_mesh_metrics_are_an_independent_gate_after_solid_readback(change):
    display = dict(volume_mm3=100., surface_mm2=100., bbox_mm=[0., 0., 0., 1., 1., 1.])
    geometry = dict(display, solid_count=1)
    good = dict(display=display)
    bounds.check_display_metrics(geometry, good)
    assert good["display_metrics"]["status"] == "metrics_match"
    bad = dict(display=display)
    with pytest.raises(ValueError):
        bounds.check_display_metrics({**geometry, **change}, bad)
    assert "display_metrics" not in bad
