"""Independent corroboration of orthographic STEP circle outlines."""

from dataclasses import replace
import json
from math import inf, nan, pi, tau

import numpy as np
import pytest

from cad_skill_core.geometry.entities import CircularEntity
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D
from cad_skill_core.modeling3d.projected_circles import _covers_turn, check_projected_circles


def _outline(center=(23, 8), radius=1.0, layer="OUTLINE", sweep=360.0):
    return CircularEntity(kind="circular", layer=layer, center=center, radius=radius,
                          sweep=sweep, source_id="part")


def _edge(z=5, axis=(0, 0, 1), sweep=tau, radius=1):
    return ((3, -2, z), radius, axis, (3 + radius, -2, z), sweep)


@pytest.fixture
def mesh():
    return build_solid_mesh(Box3D(kind="box", width=40, depth=20, height=5, source_id="part"))


def _check(mesh, arcs, circle=None):
    return check_projected_circles(mesh, [circle or _outline()], {"top": [0]}, arcs, section_mode="none")


def test_union_accepts_wrapped_complementary_intervals_and_rejects_overlaps():
    assert _covers_turn([(pi / 2, pi), (-pi / 2, pi)], 5)
    assert _covers_turn([(pi / 4, tau)], 5)
    assert not _covers_turn([(pi, pi), (-pi, pi)], 5)
    assert not _covers_turn([(0, pi + 0.2), (pi, pi - 0.1)], 5)
    assert not _covers_turn([(0, tau - 1e-8)], 1000)
    assert not _covers_turn([], 5)


@pytest.mark.parametrize("start,sweep,radius", [
    (0, 0, 2), (0, -pi, 2), (0, tau + 1e-3, 2), (0, inf, 1),
    (nan, tau, 2), (0, tau, 0), (0, tau, nan),
])
def test_nonphysical_intervals_are_not_corroboration(start, sweep, radius):
    assert not _covers_turn([(start, sweep)], radius)


def test_opposite_handed_arcs_form_one_circle_and_other_depth_is_a_separate_locus(mesh):
    stray = np.vstack((mesh.vertices, [-200., -300., -400.]))
    mesh = replace(mesh, vertices=stray)
    arcs = [_edge(sweep=pi), _edge(sweep=pi, axis=(0, 0, -1)), _edge(z=0), _edge(z=0)]
    report = _check(mesh, arcs)
    assert report["visible_circle_count"] == report["matched_count"] == 1
    assert report["status"] == "matched"
    assert report["rows"] == [{
        "view": "top", "entity_index": 0, "center_uv_mm": [3, -2], "diameter_mm": 2,
        "matching_locus_count": 2, "max_coordinate_or_radius_error_mm": 0.0,
    }]
    json.dumps(report, allow_nan=False)


@pytest.mark.parametrize("arcs", [
    [], [_edge(sweep=pi), _edge(sweep=pi)],
    [_edge(sweep=pi), _edge(z=0, sweep=pi, axis=(0, 0, -1))],
    [_edge(sweep=pi), _edge(sweep=pi, axis=(0, 0, -1), radius=1.0001)],
    [_edge(axis=(0, 1, 0))], [_edge(axis=(nan, 0, 1))], [_edge(radius=1.0004)],
    [((3, -2, 5), 1, (0, 0, 1), (4, -2, 6), tau)],
])
def test_unmatched_visible_circle_stays_unverified(mesh, arcs):
    report = _check(mesh, arcs)
    assert report["status"] == "incomplete"
    assert report["matched_count"] == 0
    assert report["rows"][0]["max_coordinate_or_radius_error_mm"] is None


def test_only_non_section_visible_orthographic_outlines_are_counted(mesh):
    entities = [_outline((23, 3)), _outline(layer="CENTER"), _outline(sweep=321),
                _outline(layer="HIDDEN"), _outline(), _outline((12, 3))]
    views = {"front": [0], "top": [1, 2, 3], "iso": [4], "left": [5]}
    arcs = [_edge(z=3, axis=(0, -1, 0)), ((3, -2, 3), 1, (-1, 0, 0), (3, -3, 3), tau)]
    report = check_projected_circles(mesh, entities, views, arcs, section_mode="none")
    assert report["visible_circle_count"] == report["matched_count"] == 2
    assert [row["center_uv_mm"] for row in report["rows"]] == [[3, 3], [2, 3]]
    section = check_projected_circles(mesh, entities, views, arcs, section_mode="half")
    assert [row["view"] for row in section["rows"]] == ["left"]
    assert _check(mesh, arcs, _outline(sweep=90))["status"] == "not_applicable"


def test_bounded_work_and_non_destructive_measurement(mesh):
    entity = _outline(radius=1.0001)
    report = _check(mesh, [_edge()], entity)
    assert report["rows"][0]["max_coordinate_or_radius_error_mm"] == pytest.approx(0.0001)
    assert entity.radius == 1.0001
    assert _check(mesh, [_edge()] * 8193)["status"] == "budget_exceeded"
    report = check_projected_circles(mesh, [entity] * 257, {"top": range(257)}, [], section_mode="none")
    assert report["status"] == "budget_exceeded" and not report["rows"]
    assert _check(replace(mesh, faces=mesh.faces[:0]), [_edge()])["status"] == "unverified_mesh"
