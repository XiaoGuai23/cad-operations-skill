"""Clearance of crossed ribs between the regular rays in a 6-DOF certificate."""

import numpy as np
import pytest

from cad_skill_core.modeling3d.assembly_mates import (
    MateConstraintSpec,
    _compute_3d_signed_solid_clearance_mm,
    _solid_mesh_to_tris_norms,
    certify_assembly_mates_with_tolerances,
)
from cad_skill_core.modeling3d.mesh_kernel import SolidMesh3D, build_solid_mesh
from cad_skill_core.modeling3d.models import ExtrudePolygon3D


def _ribbed_plate(*, top: bool, dz: float = 0.0) -> SolidMesh3D:
    # The ribs cross at [52, 53]² on 100 mm plates. Their tips have a 1 mm nominal gap.
    outline = [(0, 0), (100, 0), (100, 1), (53, 1), (53, 10), (52, 10), (52, 1), (0, 1)]
    mesh = build_solid_mesh(
        ExtrudePolygon3D(kind="extrude_polygon", outer_loop=outline, height=100, source_id="rib")
    )
    u, v, w = mesh.vertices.T
    xyz = np.column_stack((100 - w, u, 21 - v) if top else (u, 100 - w, v))
    xyz[:, 2] += dz
    bounds = (*xyz.min(axis=0), *xyz.max(axis=0))
    return SolidMesh3D(xyz, mesh.faces, mesh.expected_volume_mm3, bounds)


@pytest.mark.parametrize("travel, expected", [(0.0, 1.0), (1.0, 0.0), (1.2, -0.2), (6.0, -1.0)])
def test_crossed_rib_signed_clearance(travel: float, expected: float) -> None:
    lower = _solid_mesh_to_tris_norms(_ribbed_plate(top=False))
    upper = _solid_mesh_to_tris_norms(_ribbed_plate(top=True, dz=-travel))
    # With 5 mm of axial overlap, escaping along X or Y requires only 1 mm.
    for a, b in ((lower, upper), (upper, lower)):
        assert _compute_3d_signed_solid_clearance_mm(*a, *b) == pytest.approx(expected)


def test_offset_ribs_are_clear_even_when_plate_bounds_touch() -> None:
    lower = _solid_mesh_to_tris_norms(_ribbed_plate(top=False))
    upper, normals = _solid_mesh_to_tris_norms(_ribbed_plate(top=True, dz=-1.0))
    # Rotate by 90° about the plate center. Now the ribs are parallel
    # at x = [47, 48] and [52, 53] and their tip planes merely coincide.
    rot = np.array([[0, 1, 0], [-1, 0, 0], [0, 0, 1]])
    rotated = upper @ rot + [100, 0, 0]
    assert _compute_3d_signed_solid_clearance_mm(*lower, rotated, normals @ rot) == pytest.approx(4)


@pytest.mark.parametrize("travel, expected", [(0.8, 0.005), (1.0, 0.0), (1.2, -0.2), (6.0, -1.0)])
def test_mate_certificate_rechecks_crossed_ribs_at_axial_extremes(travel: float, expected: float) -> None:
    parts = {
        "anchor": _ribbed_plate(top=True, dz=32),
        "moving": _ribbed_plate(top=True),
        "fixed": _ribbed_plate(top=False),
    }
    mate = MateConstraintSpec(mate_id="guide", kind="coaxial", parent="anchor", child="moving")
    link = {
        "mate_id": "guide",
        "nominal_mm": 10.0,
        "hole_zone": "H7",
        "shaft_zone": "g6",
        "dof_bounds": {"tx_mm": 0.0, "ty_mm": 0.0, "tz_mm": travel},
    }
    result = certify_assembly_mates_with_tolerances(
        [mate], parts, [link], schema_version="v2", perturb_6dof=True
    )
    assert result["nominal_3d_collision_check"]["passed"]
    assert result["certified"] is (expected >= 0)
    assert result["worst_case_min_clearance_mm"] == pytest.approx(expected)
    if expected < 0:
        assert result["status"] == "interference_risk"
        witness = result["worst_case_corner_witness"]
        assert witness["governing_pair_or_mate"] == "fixed<->moving"
        assert witness["part_poses_6dof"]["moving"]["tz_mm"] == pytest.approx(-travel)
