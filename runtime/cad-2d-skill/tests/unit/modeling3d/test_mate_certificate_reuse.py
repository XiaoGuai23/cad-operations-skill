"""Within-certificate reuse must preserve independent shell and tolerance checks."""

from __future__ import annotations

import math

import numpy as np
import pytest

from cad_skill_core.modeling3d import assembly_mates as mates
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D


def test_shells_are_checked_once_per_certificate_including_repeated_feature_selectors(monkeypatch):
    mesh = build_solid_mesh(Box3D(kind="box", width=16, depth=12, height=5, source_id="part"))
    t, n = mates._solid_mesh_to_tris_norms(mesh)
    parts = {"A": (t, n), "B": (t + (0, 0, 5), n), "C": (t + (0, 0, 10), n)}
    constraints = [
        mates.MateConstraintSpec(mate_id="ab", kind="face_contact", parent="A", child="B"),
        mates.MateConstraintSpec(mate_id="bc", kind="face_contact", parent="B", child="C"),
    ]
    links = [
        {"mate_id": key, "tx_tol_mm": 0.2, "ry_tol_deg": 1.0, "pivot_xyz": [2, 0, height]}
        for key, height in (("ab", 5), ("bc", 10))
    ]
    analyzed = []
    analyze = mates._analyze_shell_normals_and_closure

    def count_analysis(tris, norms):
        analyzed.append(float(tris[:, :, 2].min()))
        return analyze(tris, norms)

    def certify():
        return mates.certify_assembly_mates_with_tolerances(
            constraints, parts, links, schema_version="v2", perturb_6dof=True,
        )

    monkeypatch.setattr(mates, "_analyze_shell_normals_and_closure", count_analysis)
    initial = certify()
    assert sorted(analyzed) == [0, 5, 10]
    assert initial["evaluated_corner_count"] == 16
    assert initial["worst_case_corner_witness"]["active_dof_count"] == 4
    assert initial["worst_case_min_clearance_mm"] < 0
    analyzed.clear()
    links[1]["ry_tol_deg"] = 3.0
    changed = certify()
    assert sorted(analyzed) == [0, 5, 10]
    assert changed["worst_case_min_clearance_mm"] < initial["worst_case_min_clearance_mm"]
    links[1]["ry_tol_deg"] = 1.0
    assert certify() == initial
    # A CAD exporter can reverse an entire closed shell. Its winding and
    # face normals must still agree when the moving mesh is reconstructed.
    for name, (tris, norms) in parts.items():
        parts[name] = (tris[:, [0, 2, 1]], -norms)
    assert certify() == initial


@pytest.mark.parametrize("rotation", [
    (0.0, 0.0, 0.0), (0.4, 0.0, 0.0), (0.0, -0.7, 0.0), (0.0, 0.0, 0.2),
    (0.1, -0.2, 0.0), (0.3, 0.0, 0.6), (0.0, 0.1, 0.7), (0.3, 0.6, 0.1),
])
def test_pivot_transform_matches_composed_axis_rotations(rotation):
    pivot = (5.0, -0.2, 3.0)
    shift = (-1.5, 2.3, 0.01)
    rx, ry, rz = rotation
    cx, cy, cz = map(math.cos, rotation)
    sx, sy, sz = map(math.sin, rotation)
    expected = (
        np.array([[cz, -sz, 0], [sz, cz, 0], [0, 0, 1]])
        @ np.array([[cy, 0, sy], [0, 1, 0], [-sy, 0, cy]])
        @ np.array([[1, 0, 0], [0, cx, -sx], [0, sx, cx]])
    )
    result = mates._se3_matrix_about_pivot(*shift, rx, ry, rz, pivot)
    np.testing.assert_array_equal(result[:3, :3], expected)
    np.testing.assert_array_equal(result[:3, 3], pivot - expected @ pivot + shift)
    np.testing.assert_array_equal(result[3], [0, 0, 0, 1])
