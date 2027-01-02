"""Exact assembly corner, clearance and witness checks on independent test solids."""

from __future__ import annotations

import numpy as np
import pytest

from cad_skill_core.modeling3d import assembly_mates as mates
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D


@pytest.mark.parametrize("k", [9, 10, 17, 33, 64, 65, 96])
def test_high_dof_corner_matrix_preserves_each_sample_and_signed_zero(k):
    extremes = [-np.ones(k), np.ones(k)]
    for axis in range(k):
        unit = np.zeros(k)
        unit[axis] = 1.0
        complement = np.ones(k)
        complement[axis] = -1.0
        extremes.extend((unit, -unit, complement, -complement))
    rng = np.random.Generator(np.random.PCG64(20260901))
    columns = []
    for _ in range(k):
        sample = (rng.permutation(64) + rng.uniform(0.0, 1.0, size=64)) / 64
        columns.append(np.where(sample < 0.45, -1.0, np.where(sample > 0.55, 1.0, (sample - 0.5) * 20.0)))
    expected = np.vstack([*extremes, np.column_stack(columns)])
    actual, strategy = mates._generate_worst_case_corners(k)
    assert strategy == "extreme_axes_plus_deterministic_lhs"
    assert actual.shape == (2 + 4 * k + 64, k)
    assert actual.tobytes() == expected.tobytes()
    actual.fill(0)
    assert mates._generate_worst_case_corners(k)[0].tobytes() == expected.tobytes()


def test_each_table_column_is_the_seeded_sample_sequence(monkeypatch):
    expected = mates._seeded_lhs_columns(64)
    table = mates._reference_lhs_columns()
    assert table.shape == (64, 64)
    assert not table.flags.writeable
    assert table.tobytes() == expected.tobytes()

    def unexpected(_):
        pytest.fail("A supported, verified sample grid should not require a generator")

    monkeypatch.setattr(mates, "_seeded_lhs_columns", unexpected)
    for k in (9, 18, 31, 63, 64):
        actual = mates._generate_worst_case_corners(k)[0][-64:]
        assert actual.tobytes() == expected[:k].T.tobytes()
        assert not np.shares_memory(actual, table)


@pytest.mark.parametrize("damage", ["missing", "malformed", "number", "shape", "oversize"])
def test_changed_or_unavailable_sampling_table_recomputes_all_columns(monkeypatch, tmp_path, damage):
    import json

    table_path = tmp_path / "tolerance_lhs.json"
    expected = mates._seeded_lhs_columns(64)
    data = expected.tolist()
    if damage == "malformed":
        table_path.write_text("[[", encoding="utf8")
    elif damage == "oversize":
        table_path.write_text(" " * 65536 + json.dumps(data), encoding="utf8")
    elif damage != "missing":
        if damage == "number":
            data[0][0] += 0.125
        else:
            data.pop()
        table_path.write_text(json.dumps(data), encoding="utf8")

    monkeypatch.setattr(mates, "_LHS_TABLE_PATH", table_path)
    mates._reference_lhs_columns.cache_clear()
    try:
        assert mates._reference_lhs_columns() is None
        actual, _ = mates._generate_worst_case_corners(20)
        assert actual[-64:].tobytes() == expected[:20].T.tobytes()
    finally:
        mates._reference_lhs_columns.cache_clear()


def _box():
    mesh = build_solid_mesh(Box3D(kind="box", width=18, depth=13, height=5, source_id="housing"))
    return mates._solid_mesh_to_tris_norms(mesh)


@pytest.mark.parametrize("shift,angle", [(0.2, 1.5), (7.0, 0.0), (0.25, 2.1)])
def test_nominal_separation_is_not_reused_for_moving_or_skewed_parts(monkeypatch, shift, angle):
    tris, normals = _box()
    parts = {
        "base": (tris, normals),
        "arm": (tris + (0, 0, 5), normals),
        "obstacle": (tris + (21, 0, 5), normals),
        "remote": (tris + (-43, 3, 4), normals),
    }
    constraint = mates.MateConstraintSpec(mate_id="fit", kind="face_contact", parent="base", child="arm")
    links = [{
        "mate_id": "fit", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6",
        "tx_tol_mm": shift, "ry_tol_deg": angle, "pivot_xyz": [9, 0, 5],
    }]

    def certify():
        return mates.certify_assembly_mates_with_tolerances(
            [constraint], parts, links, schema_version="v2", perturb_6dof=True,
        )

    actual = certify()
    assert actual["sensitivity_ranking"]
    if shift > 3.0:
        assert actual["worst_case_corner_witness"]["governing_pair_or_mate"] == "arm<->obstacle"
        assert actual["worst_case_min_clearance_mm"] < 0.0
    monkeypatch.setattr(mates, "_nominal_gap_exceeds", lambda *args: False)
    assert certify() == actual


@pytest.mark.parametrize("gap", [-1.0, 0.0, 0.2, 0.2 + 1e-12, 1.5])
def test_nominal_gap_bound_is_strict_and_handles_origin_and_scale(gap):
    for axis in range(3):
        for offset in (0.0, -2.0, 1e8):
            a = (offset, offset, offset, offset + 2, offset + 2, offset + 2)
            b = list(a)
            b[axis] += 2.0 + gap
            b[axis + 3] += 2.0 + gap
            assert mates._nominal_gap_exceeds(a, b, 0.2) is (gap == 1.5)
            assert mates._nominal_gap_exceeds(b, a, 0.2) is (gap == 1.5)
            if gap <= 0.0:
                assert not mates._nominal_gap_exceeds(a, b, -2.0)


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), -float("inf")])
def test_nominal_gap_never_prunes_an_indeterminate_bound(invalid):
    a = (0.0, 0.0, 0.0, 1.0, 1.0, 1.0)
    b = (4.0, 0.0, 0.0, 5.0, 1.0, 1.0)
    bad = (*b[:-1], invalid)
    assert not mates._nominal_gap_exceeds(a, b, invalid)
    assert not mates._nominal_gap_exceeds(a, bad, 0.2)
    assert not mates._nominal_gap_exceeds(bad, a, 0.2)


def test_nominal_broad_phase_keeps_spaced_direct_mates_and_drops_only_remote_pairs(monkeypatch):
    tris, normals = _box()
    parts = {
        "base": (tris, normals),
        "slide": (tris + (0, 0, 7), normals),
        "wall": (tris + (100, 0, 5), normals),
    }
    constraint = mates.MateConstraintSpec(mate_id="fit", kind="face_contact", parent="base", child="slide")
    links = [{
        "mate_id": "fit", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6",
        "tx_tol_mm": 0.1,
    }]
    measured = []
    exact = mates._compute_3d_signed_solid_clearance_mm

    def record(*args, **kwargs):
        measured.append((kwargs["bbox_a"], kwargs["bbox_b"]))
        return exact(*args, **kwargs)

    def certify():
        return mates.certify_assembly_mates_with_tolerances(
            [constraint], parts, links, schema_version="v2", perturb_6dof=True,
        )

    monkeypatch.setattr(mates, "_compute_3d_signed_solid_clearance_mm", record)
    actual = certify()
    assert len(measured) == 1
    base, slide = measured[0]
    assert slide[2] - base[5] == 2.0

    measured.clear()
    monkeypatch.setattr(mates, "_nominal_gap_exceeds", lambda *args: False)
    assert certify() == actual
    assert len(measured) == 3


@pytest.mark.parametrize(
    "travel,signs,corner,drivers",
    [
        ((2.0, 0.25, 0.5, 0.125), [1, -1, 1, -1], 5, ["m1", "m3"]),
        ((0.25, 2.0, 0.125, 0.5), [-1, 1, -1, 1], 10, ["m2", "m4"]),
    ],
)
def test_two_parent_beam_witness_and_independent_sensitivity_probes(travel, signs, corner, drivers):
    # Both supports reach the beam. Whichever chain has 2 + 0.5 mm travel
    # closes the 1 mm wall gap first, while its opposite can retreat 0.375 mm.
    tris, normals = _box()
    offsets = {"base": (0, 0), "left": (-12, 5), "right": (12, 5), "beam": (0, 10), "wall": (19, 11)}
    parts = {part: (tris + (dx, 0, dz), normals) for part, (dx, dz) in offsets.items()}
    edges = [("base", "left"), ("base", "right"), ("left", "beam"), ("right", "beam")]
    constraints = [
        mates.MateConstraintSpec(mate_id=f"m{i}", kind="face_contact", parent=a, child=b)
        for i, (a, b) in enumerate(edges, 1)
    ]
    links = [{"mate_id": f"m{i}", "tx_tol_mm": value} for i, value in enumerate(travel, 1)]
    report = mates.certify_assembly_mates_with_tolerances(
        constraints, parts, links, schema_version="v2", perturb_6dof=True,
    )
    witness = report["worst_case_corner_witness"]
    assert report["evaluated_corner_count"] == 16
    assert report["worst_case_min_clearance_mm"] == -1.5
    assert report["max_kinematic_loop_residual_mm"] == 2.875
    assert witness["governing_pair_or_mate"] == "beam<->wall"
    assert witness["corner_index"] == corner
    assert witness["corner_signs"] == signs
    assert witness["part_transforms_4x4"]["beam"][0][3] == 2.5
    ranking = report["sensitivity_ranking"]
    assert [entry["mate_id"] for entry in ranking[:2]] == drivers
    assert [entry["clearance_swing_mm"] for entry in ranking] == [1.5, 1.0, 0.0005, 0.00025]
