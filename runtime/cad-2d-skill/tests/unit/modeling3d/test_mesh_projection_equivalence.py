"""Differential checks for mesh DFM and assembly clearance projections."""

from __future__ import annotations

import numpy as np
import pytest

from cad_skill_core.inspection.brep_dfm import _first_mesh_ray_hits, _mesh_aabb_pairs
from cad_skill_core.modeling3d import assembly_mates as mates
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D


@pytest.mark.parametrize("dimensions", [2, 3])
def test_blocked_box_pairs_equal_exhaustive_including_shared_boundaries(dimensions):
    rng = np.random.default_rng(684)
    lo = rng.integers(-4, 5, (269, dimensions)).astype(float)
    hi = lo if dimensions == 2 else lo + rng.integers(0, 5, lo.shape)
    tri_lo = rng.integers(-6, 7, (839, dimensions)).astype(float)
    tri_hi = tri_lo + rng.integers(0, 7, tri_lo.shape)
    expected = ((lo[:, None] <= tri_hi) & (hi[:, None] >= tri_lo)).all(axis=2)
    counts = np.zeros_like(expected, dtype=int)
    for rays, triangles in _mesh_aabb_pairs(lo, hi, tri_lo, tri_hi):
        np.add.at(counts, (rays, triangles), 1)
    np.testing.assert_array_equal(counts, expected)
    assert not list(_mesh_aabb_pairs(lo[:0], hi[:0], tri_lo, tri_hi))
    assert not list(_mesh_aabb_pairs(lo, hi, tri_lo[:0], tri_hi[:0]))


def test_first_ray_hits_accept_shared_edges_and_reject_self_hits():
    # Two triangles share the centre diagonal. The farther plane comes first.
    xy = np.array([[[0, 0], [2, 0], [2, 2]], [[0, 0], [2, 2], [0, 2]]])
    triangles = np.concatenate([
        np.dstack((xy, np.full((2, 3), z))) for z in (2.5, 1.0, 0.001, -1.0)
    ])
    points = np.array([[1, 1, 0], [1, 1, 1], [3, 3, 0], [1, 1, 0], [1, 1, 0]], dtype=float)
    directions = np.array([[0, 0, 1]] * 3 + [[0, 0, -1], [1, 0, 0]], dtype=float)
    v0, v1, v2 = triangles.transpose(1, 0, 2)
    hits = _first_mesh_ray_hits(
        points, directions, v0, v1 - v0, v2 - v0,
        triangles.min(axis=1), triangles.max(axis=1), ray_cap=3.0,
    )
    np.testing.assert_allclose(hits, [1.0, 1.5, np.inf, 1.0, np.inf])


def _box():
    mesh = build_solid_mesh(Box3D(kind="box", width=16, depth=12, height=5, source_id="part"))
    return mates._solid_mesh_to_tris_norms(mesh)


@pytest.mark.parametrize("angles", [(0, 0, 0), (0.13, -0.16, 0.34), (-0.48, 0.1, 0.07)])
def test_paired_grid_matches_general_interval_solver_on_all_axes(angles):
    ta, na = _box()
    matrix = mates._se3_matrix_about_pivot(0.74, 2.1, 1.8, *angles, (2, 3, 4))
    tb, nb = mates._apply_world_matrix_to_tris(ta, matrix)
    for perm in ((0, 1, 2), (1, 2, 0), (2, 0, 1)):
        a, b = ta[:, :, perm], tb[:, :, perm]
        x0, y0, _ = np.maximum(a.min(axis=(0, 1)), b.min(axis=(0, 1)))
        x1, y1, _ = np.minimum(a.max(axis=(0, 1)), b.max(axis=(0, 1)))
        rx = x0 + (x1 - x0) * mates._GRID21_U_UNIT
        ry = y0 + (y1 - y0) * mates._GRID21_V_UNIT
        hits_a = mates._ray_solid_z_intervals_arrays(a, na[:, perm], rx, ry, x0, x1, y0, y1)
        hits_b = mates._ray_solid_z_intervals_arrays(b, nb[:, perm], rx, ry, x0, x1, y0, y1)
        expected = mates._max_z_interval_overlap_arrays(*hits_a, *hits_b, rx.size)
        assert expected > 0
        assert mates._simple_grid_overlap(a, na[:, perm], b, nb[:, perm], rx, ry) == expected


def test_stacked_shells_and_degenerate_projections_require_general_solver():
    t, n = _box()
    x, y = np.array([0.1, 0.9]), np.array([-0.7, 1.1])
    stacked = np.concatenate([t, t + (0, 0, 9)])
    both_norms = np.concatenate([n, n])
    assert mates._simple_grid_overlap(stacked, both_norms, t, n, x, y) is None
    # A probe entirely in the air gap between the shells must stay clear.
    probe = t * (0.5, 0.5, 0.4) + (0, 0, 6)
    assert mates._compute_3d_signed_solid_clearance_mm(stacked, both_norms, probe, n) == pytest.approx(1.0)
    collapsed = np.concatenate([t, np.zeros((1, 3, 3))])
    assert mates._simple_grid_overlap(collapsed, np.vstack([n, [0, 0, 1]]), t, n, x, y) is None
    assert mates._simple_grid_overlap(t, n, t, n, x + 20.0, y) is None


def test_penetration_bound_preserves_strictly_worse_hits_and_exact_rechecks():
    t, n = _box()
    shifted = t + (0.25, 0.5, 4.75)
    args = t, n, shifted, n
    exact = mates._compute_3d_signed_solid_clearance_mm(*args)
    assert exact == pytest.approx(-0.25)
    assert mates._compute_3d_signed_solid_clearance_mm(*args, penetration_cutoff=0.5) == np.inf
    assert mates._compute_3d_signed_solid_clearance_mm(*args, penetration_cutoff=0.24) == exact
    assert mates._compute_3d_signed_solid_clearance_mm(*args) == exact


def test_certificate_preserves_witness_and_sensitivity_with_multiple_pivots(monkeypatch):
    t, n = _box()
    parts = {"base": (t, n), "middle": (t + (0, 0, 5), n), "upper": (t + (0, 0, 10), n)}
    constraints = [
        mates.MateConstraintSpec(mate_id="m1", kind="face_contact", parent="base", child="middle"),
        mates.MateConstraintSpec(mate_id="m2", kind="face_contact", parent="middle", child="upper"),
    ]
    links = [
        {"mate_id": "m1", "tx_tol_mm": 0.3, "ry_tol_deg": 1.5, "pivot_xyz": [1, 1, 5]},
        {"mate_id": "m2", "tx_tol_mm": 0.3, "ry_tol_deg": 1.5, "pivot_xyz": [-3, 1, 10]},
    ]

    def certificate():
        return mates.certify_assembly_mates_with_tolerances(
            constraints, parts, links, schema_version="v2", perturb_6dof=True
        )

    actual = certificate()
    assert actual["worst_case_min_clearance_mm"] < 0
    assert actual["sensitivity_ranking"]
    monkeypatch.setattr(mates, "_simple_grid_overlap", lambda *args: None)
    assert actual == certificate()
