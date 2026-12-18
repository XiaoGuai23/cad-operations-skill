"""A geometry candidate may explain motion, never identify an authorized target."""
from hashlib import sha256
import json
import math

import ezdxf
from ezdxf.math import Matrix44
import pytest

from cad_skill_core.rendering.vector_scene import compute_dxf_vector_diff


_CENTERS = [(12, 14), (70, 10), (25, 60), (80, 55), (50, 35), (33, 30), (68, 28), (15, 45)]


def _draw(tmp_path, *, case, angle=0):
    before, after = tmp_path / "a.dxf", tmp_path / "b.dxf"
    doc = ezdxf.new("R2018", units=4)
    doc.layers.new("GEOM")
    space = doc.modelspace()
    points = _CENTERS
    if case == "symmetric":
        points = [(50, 10), (7, 34), (19, -21), (-50, -10), (-7, -34), (-19, 21)]
    if case == "too_few":
        points = points[:5]
    holes = [space.add_circle(center, 3, dxfattribs={"layer": "GEOM"}) for center in points]
    if case == "mixed":
        space.add_lwpolyline([(0, 0), (100, 0), (100, 80), (0, 80)], close=True)
        space.add_line((3, 4), (12, 47))
        space.add_text("AX1", height=3).set_placement((28, 67))
        space.add_linear_dim((0, -12), (0, 0), (100, 0)).render()
    if case in ("other_changed", "repeated"):
        label = space.add_text("part A", height=3).set_placement((10, 30))
        if case == "repeated":
            space.add_text("part A", height=3).set_placement((10, 30))
    doc.saveas(before)
    if case in {"mirror", "stretch"}:
        # Move the centres only, keeping the holes circular and planar.
        for hole in holes:
            x, y, _ = hole.dxf.center
            hole.dxf.center = (x * (-1 if case == "mirror" else 1.5), y)
    transform = Matrix44.chain(Matrix44.scale(1.25 if case == "scale" else 1),
                               Matrix44.z_rotate(angle), Matrix44.translate(147, 253, 0))
    for entity in space:
        entity.transform(transform)
    if case == "other_changed":
        label.dxf.text = "part B"
    if case == "radius":
        holes[1].dxf.radius += .25
    elif case != "rigid":
        holes[1].translate(40 if case == "remote_replacement" else 3, 0, 0)
    if case == "two_outliers":
        holes[3].translate(0, 2, 0)
    if case == "hidden_style_change":
        holes[1].dxf.color = 3
    if case == "different_units":
        doc.units = 1
    if case == "missing":
        space.delete_entity(holes[-1])
    if case == "wrong_type":
        space.delete_entity(holes[-1])
        space.add_line((0, 0), (1, 1))
    pairs = {}
    for entity in reversed(list(space)):
        old = entity.dxf.handle
        if case == "partial" and entity is holes[0]:
            continue
        new = doc.entitydb.next_handle()
        assert doc.entitydb.reset_handle(entity, new)
        pairs[old] = new
    doc.saveas(after)
    return before, after, pairs, holes[1].dxf.handle


def _evidence(a, b):
    hashes = [sha256(p.read_bytes()).hexdigest() for p in (a, b)]
    strict = compute_dxf_vector_diff(a, b)
    result = compute_dxf_vector_diff(a, b, include_registration=True)
    evidence = result.pop("registration_evidence")
    assert strict == result
    assert [sha256(p.read_bytes()).hexdigest() for p in (a, b)] == hashes
    assert not result["geometry_comparison"]["registration"]["applied"]
    json.dumps(evidence, allow_nan=False)
    return result, evidence


@pytest.mark.parametrize("angle", [0, math.pi / 2, .43])
@pytest.mark.parametrize("case", ["move", "radius", "rigid", "mixed"])
def test_independent_landmarks_explain_rigid_motion_and_one_local_edit(tmp_path, case, angle):
    a, b, pairs, moved = _draw(tmp_path, case=case, angle=angle)
    result, fit = _evidence(a, b)
    assert result["summary"]["added"] == result["summary"]["deleted"] == len(pairs)
    assert fit["status"] == "estimated", fit
    assert fit["method"] == "rigid_geometry_candidates"
    assert fit["manual_confirmation_required"] and not fit["applied"]
    assert fit["transform"]["rotation_deg"] == pytest.approx(math.degrees(angle))
    assert fit["transform"]["translation"] == pytest.approx([147, 253])
    assert {p["before_handle"]: p["after_handle"] for p in fit["handle_pairs"]} == pairs
    assert fit["residual_count"] == (0 if case == "rigid" else 1)
    if case != "rigid":
        change, = fit["residual_changes"]
        assert change["after"]["handle"] == moved == pairs[change["before"]["handle"]]
        if case == "radius":
            assert "radius" in change["categories"]
        else:
            assert change["delta"] == pytest.approx([3, 0], abs=1e-8)
            assert "position" in change["categories"]


@pytest.mark.parametrize("case", [
    "partial", "mirror", "stretch", "scale", "too_few", "symmetric", "repeated", "other_changed",
    "different_units", "missing", "wrong_type", "two_outliers", "remote_replacement", "hidden_style_change",
])
def test_unreliable_new_handle_correspondences_remain_pending(tmp_path, case):
    a, b, _, _ = _draw(tmp_path, case=case, angle=.43)
    _, fit = _evidence(a, b)
    assert fit["status"] == "pending_confirmation" and fit["reason"]
    assert "transform" not in fit and "handle_pairs" not in fit and "residual_count" not in fit
