"""Guard the optional B-Rep view path independently of a local OCP installation."""
from types import SimpleNamespace

import ezdxf
import pytest

from cad_skill_core.modeling3d import projected_extrema as recovery, step_hlr
from cad_skill_core.modeling3d.step_integrity import StepIntegrityError

_VIEWS = ("front", "top", "left")
_MESH = SimpleNamespace(faces=[1])
# Actual world extents and a deliberately under-sampled X span.
_ENVELOPE = {
    "step_bounds_status": "corroborated",
    "step_bounds_mm": [15., 10., 20., 40., 28., 24.],
    "mesh_bounds_mm": [15.003, 10., 20., 39.997, 28., 24.],
}


def _reports():
    model = ezdxf.new("R2013").modelspace()
    reports = {}
    for view, (x, y, a, b) in zip(_VIEWS, [(15., 20., 40., 24.), (15., 10., 40., 28.), (-28., 20., -10., 24.)]):
        name = view.upper()
        wire = [(x, y), (x, b), (a, b), (a, y), (x, y)]
        lines = [model.add_line(p, q, dxfattribs={"layer": name + "_VISIBLE"}) for p, q in zip(wire, wire[1:])]
        lines.append(model.add_line((x, y), (a, b), dxfattribs={"layer": name + "_HIDDEN"}))
        reports[view] = {"_entities": lines}
    return reports


def _run(monkeypatch, reports):
    monkeypatch.setattr(step_hlr, "_read_projection_step", lambda path: ("validated", False))
    monkeypatch.setattr(step_hlr, "_project_with_ocp_hlr", lambda *args: (reports, False))
    return recovery.recover_step_views(None, _MESH, _ENVELOPE, _VIEWS, "part")


def test_verified_world_coordinates_use_the_same_origin_as_the_circle_checks(monkeypatch):
    result, evidence = _run(monkeypatch, _reports())
    assert evidence["status"] == "corroborated" and evidence["mesh_span_mismatch_axes"] == ["x"]
    assert evidence["views"]["front"]["span_mm"] == pytest.approx([25., 4.])
    assert result["front"][0].start == pytest.approx([-.003, 0.])
    assert result["left"][0].start == pytest.approx([0., 0.])
    assert all([e.layer for e in row] == ["OUTLINE"] * 4 + ["HIDDEN"] for row in result.values())


@pytest.mark.parametrize("case", ["match", "mismatch", "unavailable", "subset", "iso", "same_display"])
def test_unaffected_or_unconfirmed_mesh_never_requests_the_optional_reader(monkeypatch, case):
    envelope, views = _ENVELOPE.copy(), _VIEWS
    if case == "match":
        envelope["mesh_bounds_mm"] = envelope["step_bounds_mm"]
    elif case == "same_display":
        envelope["mesh_bounds_mm"] = [15.001, 10., 20., 39.999, 28., 24.]
    elif case == "mismatch":
        envelope["step_bounds_status"] = "mesh_mismatch"
    elif case == "unavailable":
        envelope = {}
    elif case == "iso":
        views += ("iso",)
    else:
        views = _VIEWS[:2]
    monkeypatch.setattr(step_hlr, "_read_projection_step", lambda _: pytest.fail("unexpected STEP import"))
    assert recovery.recover_step_views(None, _MESH, envelope, views, "part") == (None, None)


@pytest.mark.parametrize("problem", ["missing_view", "shift", "hidden", "curve", "budget", "points", "inconsistent"])
def test_reprojection_is_all_or_nothing_and_cannot_hide_an_extent(monkeypatch, problem):
    reports = _reports()
    lines = reports["front"]["_entities"]
    if problem == "missing_view":
        del reports["top"]
    elif problem == "shift":
        for line in lines:
            line.translate(.002, 0, 0)
    elif problem == "hidden":
        for line in lines:
            line.dxf.layer = "FRONT_HIDDEN"
    elif problem == "curve":
        lines.append(lines[0].doc.modelspace().add_point((15., 20.), dxfattribs={"layer": "FRONT_VISIBLE"}))
    elif problem == "budget":
        monkeypatch.setattr(recovery, "_MAX_ENTITIES", 14)
    elif problem == "points":
        monkeypatch.setattr(recovery, "_MAX_POINTS", 4)
    else:
        for view, dx in (("front", -.0008), ("top", .0008)):
            for line in reports[view]["_entities"]:
                for attr in ("start", "end"):
                    v = line.dxf.get(attr)
                    if v.x == 40.:
                        line.dxf.set(attr, (v.x + dx, v.y))
    result, report = _run(monkeypatch, reports)
    assert result is None and report["status"] == "pending_confirmation"
    if problem == "inconsistent":
        assert report["reason"] == "inconsistent_views"


def test_integrity_rejection_propagates_and_optional_failure_cannot_pass(monkeypatch):
    def broken(path):
        raise RuntimeError("optional projection failed")

    def invalid(path):
        raise StepIntegrityError("mixed solids")

    monkeypatch.setattr(step_hlr, "_read_projection_step", broken)
    result, info = recovery.recover_step_views(None, _MESH, _ENVELOPE, _VIEWS, "part")
    assert result is None and info["status"] == "pending_confirmation" and info["reason"] == "RuntimeError"
    monkeypatch.setattr(step_hlr, "_read_projection_step", invalid)
    with pytest.raises(StepIntegrityError, match="mixed solids"):
        recovery.recover_step_views(None, _MESH, _ENVELOPE, _VIEWS, "part")


def test_degenerate_arc_and_unbounded_spline_do_not_become_circles_or_partial_segments():
    model = ezdxf.new().modelspace()
    arc = model.add_arc((0., 0.), 8., start_angle=90., end_angle=90.)
    with pytest.raises(ValueError, match="invalid_arc"):
        recovery._convert_curve(arc, (0., 0.), "OUTLINE", "part", 100)
    spline = model.add_spline(fit_points=[(0., 0.), (1., 1.), (2., 1.), (3., 0.)])
    with pytest.raises(ValueError, match="point_budget"):
        recovery._convert_curve(spline, (0., 0.), "OUTLINE", "part", 3)
    curve, count = recovery._convert_curve(spline, (0., 0.), "OUTLINE", "part", 4)
    assert count == 4 and curve.vertices[1] == (1., 1.)


@pytest.mark.parametrize("shifted_view,accepted", [("front", False), ("top", True)])
def test_each_linear_dimension_has_the_solid_reading_and_every_view_is_within_extent_limits(
    monkeypatch, shifted_view, accepted,
):
    # Both spans are within 0.001 mm. The front owns the width dimension,
    # so unlike the top it also has to agree at the displayed precision.
    envelope = dict(_ENVELOPE, step_bounds_mm=[15., 10., 20., 40.0052, 28., 24.])
    reports = _reports()
    for view in ("front", "top"):
        for line in reports[view]["_entities"]:
            for field in ("start", "end"):
                v = line.dxf.get(field)
                if v.x == 40.:
                    line.dxf.set(field, (40.0048 if shifted_view == view else 40.0052, v.y))
    monkeypatch.setattr(step_hlr, "_read_projection_step", lambda _: ("validated", False))
    monkeypatch.setattr(step_hlr, "_project_with_ocp_hlr", lambda *args: (reports, False))
    result, info = recovery.recover_step_views(None, _MESH, envelope, _VIEWS, "part")
    assert (result is not None) == accepted
    assert info["status"] == ("corroborated" if accepted else "pending_confirmation")


def test_recovered_round_silhouette_does_not_assign_a_hole_or_repeat_the_two_lengths():
    from cad_skill_core.geometry.entities import CircularEntity
    from cad_skill_core.modeling3d.hlr_projector import _StepEdgeHints, build_hlr_multi_view_entities
    from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
    from cad_skill_core.modeling3d.models import Box3D

    mesh = build_solid_mesh(Box3D(kind="box", source_id="shape", width=20., depth=20., height=20.))
    # A projected circular silhouette need not have a matching planar rim.
    views = {name: [CircularEntity(kind="circular", source_id="shape", layer="OUTLINE",
                                   radius=10., center=(10., 10.))] for name in _VIEWS}
    proof = {}
    _, _, _, dims = build_hlr_multi_view_entities(
        mesh, source_id="shape", step_hints=_StepEdgeHints(circle_arcs=()),
        _recovered_views=views, dimension_report=proof,
    )
    assert proof["circle_edge_check"]["status"] == "incomplete"
    assert [d["kind"] for d in dims] == ["linear", "linear", "linear"]


def test_large_mesh_skips_optional_reprojection(monkeypatch):
    monkeypatch.setattr(recovery, "_MAX_FACES", 0)
    monkeypatch.setattr(step_hlr, "_read_projection_step", lambda _: pytest.fail("budget exceeded"))
    result, info = recovery.recover_step_views(None, _MESH, _ENVELOPE, _VIEWS, "part")
    assert result is None and info["reason"] == "mesh_budget"
