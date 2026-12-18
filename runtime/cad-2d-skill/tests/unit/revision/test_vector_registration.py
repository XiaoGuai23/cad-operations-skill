"""A similarity fit explains global motion without changing the original diff."""

import json
import math

import ezdxf
from ezdxf.math import Matrix44
import pytest

from cad_skill_core.rendering.vector_scene import compute_dxf_vector_diff
from cad_skill_core.revision.common import sha256_file


_CENTERS = [(12, 14), (70, 10), (25, 60), (80, 55), (50, 35), (33, 30), (68, 28), (15, 45)]


def _drawing(points=_CENTERS, *, skip=0, units=4):
    doc = ezdxf.new("R2018")
    doc.units = units
    for name in ("GEOM", "DIMS", "NOTE"):
        doc.layers.new(name)
    for _ in range(skip):
        doc.entitydb.next_handle()
    for i, center in enumerate(points):
        doc.modelspace().add_circle(center, (2, 4, 7, 3, 5, 2, 5, 3)[i % 8], dxfattribs={"layer": "GEOM"})
    return doc


def _compare(a, b):
    previous = [sha256_file(p) for p in (a, b)]
    strict = compute_dxf_vector_diff(a, b)
    assert "registration_evidence" not in strict
    result = compute_dxf_vector_diff(a, b, include_registration=True)
    evidence = result.pop("registration_evidence")
    assert result == strict == compute_dxf_vector_diff(a, b, include_registration=False)
    assert previous == [sha256_file(p) for p in (a, b)]
    assert not result["geometry_comparison"]["registration"]["applied"]
    json.dumps(evidence, allow_nan=False)
    return result, evidence


def _expect_pending(a, b):
    _, evidence = _compare(a, b)
    assert evidence["status"] == "pending_confirmation" and evidence["reason"]
    assert "transform" not in evidence and "residual_count" not in evidence


@pytest.mark.parametrize("case", [
    "identical", "newhandles", "move", "shift", "shiftmove", "rotate", "layerstyle",
    "layer", "text", "paper", "dim", "delete", "add", "dim_block", "polyline",
])
def test_drawing_changes_with_linear_dimension_and_text(tmp_path, case):
    a, b = tmp_path / "a.dxf", tmp_path / "b.dxf"
    doc = _drawing()
    space = doc.modelspace()
    hole = list(space)[1]
    outline = space.add_lwpolyline([(0, 0), (100, 0), (100, 80), (0, 80)], close=True)
    space.add_line((3, 4), (12, 47))
    label = space.add_text("AX1", height=3).set_placement((28, 67))
    dim = space.add_linear_dim((0, -12), (0, 0), (100, 0))
    dim.render()
    doc.saveas(a)
    if case in {"shift", "shiftmove", "dim_block", "polyline", "rotate"}:
        angle = math.pi / 2 if case == "rotate" else 0
        matrix = Matrix44.chain(Matrix44.z_rotate(angle), Matrix44.translate(147, 253, 0))
        for e in space:
            e.transform(matrix)
    if case in {"move", "shiftmove"}:
        hole.translate(3, 0, 0)
    elif case == "layerstyle":
        doc.layers.get("GEOM").dxf.color = 5
    elif case == "layer":
        hole.dxf.layer = "NOTE"
    elif case == "text":
        label.dxf.text = "AX2"
    elif case == "paper":
        doc.layout().add_line((0, 0), (1, 1))
    elif case == "dim":
        dim.dimension.dxf.text = "95"
    elif case == "dim_block":
        block = doc.blocks.get(dim.dimension.dxf.geometry)
        block.query("MTEXT").first.text = "95"
    elif case == "polyline":
        outline[2] = (250, 333)
    elif case == "delete":
        space.delete_entity(hole)
    elif case == "add":
        space.add_circle((28, 5), 2)
    elif case == "newhandles":
        for e in space:
            doc.entitydb.reset_handle(e, doc.entitydb.next_handle())
    doc.saveas(b)
    if case in {"newhandles", "delete", "add"}:
        _expect_pending(a, b)
        return
    strict, evidence = _compare(a, b)
    assert evidence["status"] == "estimated" and not evidence["applied"]
    assert evidence["residual_count"] == (0 if case in {"identical", "shift", "rotate"} else 1)
    assert not evidence["truncated"]
    if case in {"shift", "shiftmove", "rotate", "dim_block", "polyline"}:
        assert strict["summary"]["total_changed"] == strict["geometry_comparison"]["summary"]["modified"] == 12
        assert strict["ghost_before_primitives"] and strict["preview_after_primitives"]
        assert evidence["transform"]["translation"] == pytest.approx([147, 253])
        assert evidence["transform"]["rotation_deg"] == pytest.approx(90 if case == "rotate" else 0)
    if case in {"move", "shiftmove"}:
        entry, = evidence["residual_changes"]
        assert entry["handle"] == hole.dxf.handle
        assert entry["delta"] == [3.0, 0.0] and entry["distance"] == 3
        assert entry["before"]["position"] == [70, 10, 0]
        assert entry["registered_before"]["position"] == ([217, 263, 0] if case == "shiftmove" else [70, 10, 0])
        landmarks = evidence["landmarks"]
        assert landmarks["candidate_count"] == landmarks["inlier_count"] + 1
        assert landmarks["inlier_count"] == len(landmarks["inlier_handles"]) >= 4
        assert hole.dxf.handle not in landmarks["inlier_handles"] and landmarks["rms_error"] < 1e-10
    elif case in {"paper", "layerstyle"}:
        assert evidence["residual_changes"] == [
            {"status": "structural", **strict["geometry_comparison"]["structural_changes"][0]}
        ]
    elif case in {"dim", "layer", "text", "polyline", "dim_block"}:
        expected = {"dim": "dimension_value", "layer": "layer", "text": "text"}.get(case, "geometry_or_attributes")
        assert expected in evidence["residual_changes"][0]["categories"]


def test_positive_uniform_scale_and_rotation_keep_a_local_radius_edit(tmp_path):
    a, b = tmp_path / "a.dxf", tmp_path / "b.dxf"
    doc = _drawing()
    doc.saveas(a)
    matrix = Matrix44.chain(Matrix44.scale(2.5), Matrix44.z_rotate(math.radians(-37)),
                            Matrix44.translate(-103, 55, 0))
    for e in doc.modelspace():
        e.transform(matrix)
    e.dxf.radius += 0.25
    doc.saveas(b)
    strict, evidence = _compare(a, b)
    assert strict["summary"]["modified"] == len(_CENTERS)
    assert evidence["transform"]["scale"] == pytest.approx(2.5)
    assert evidence["transform"]["rotation_deg"] == pytest.approx(-37)
    assert evidence["transform"]["translation"] == pytest.approx([-103, 55])
    item, = evidence["residual_changes"]
    assert item["categories"] == ["radius"] and item["handle"] == e.dxf.handle


@pytest.mark.parametrize("points", [
    [], _CENTERS[:3], [(1, 2), (4, 2), (9, 2), (16, 2.00001)],
    [(0, 0), (12, 0), (12, 12), (0, 12)], _CENTERS + [_CENTERS[0]],
    [(i, i % 7) for i in range(65)],
])
def test_degenerate_ambiguous_and_oversized_inputs_are_not_registered(tmp_path, points):
    a = tmp_path / "a.dxf"
    _drawing(points).saveas(a)
    _expect_pending(a, a)


@pytest.mark.parametrize("edit", ["move", "radius"])
def test_one_edited_hole_cannot_hide_symmetry_after_handle_permutation(tmp_path, edit):
    # Opposite holes exchange handles. After one outlier is removed, the
    # remaining five appear to prove a -90 degree fit instead of +90 degrees.
    centers = [(50, 10), (7, 34), (19, -21), (-50, -10), (-7, -34), (-19, 21)]
    outlines = [
        [(-60, -45), (60, -45), (60, 45), (-40, 45), (-60, 25)],
        [(1, 1), (7, 18), (15, 11)],
    ]
    a, b = tmp_path / "a.dxf", tmp_path / "b.dxf"
    for path, order in ((a, range(6)), (b, [3, 4, 5, 0, 1, 2])):
        doc = _drawing([])
        space = doc.modelspace()
        holes = {i: space.add_circle(centers[i], 3) for i in order}
        for points in (outlines if path == a else reversed(outlines)):
            space.add_lwpolyline(points, close=True)
        if path == b:
            matrix = Matrix44.chain(Matrix44.z_rotate(math.pi / 2), Matrix44.translate(147, 253, 0))
            for entity in space:
                entity.transform(matrix)
            if edit == "move":
                holes[0].translate(3, 0, 0)
            else:
                holes[0].dxf.radius += 1
        doc.saveas(path)
    for left, right in ((a, b), (b, a)):
        strict, evidence = _compare(left, right)
        assert strict["summary"]["modified"] == 8
        assert evidence == {"status": "pending_confirmation", "reason": "ambiguous_landmarks"}


def test_asymmetric_outlier_cannot_disambiguate_symmetric_inliers(tmp_path):
    a, b = tmp_path / "a.dxf", tmp_path / "b.dxf"
    doc = _drawing([(0, 0), (30, 0), (30, 30), (0, 30), (7, 12)])
    doc.saveas(a)
    list(doc.modelspace())[-1].translate(3, 0, 0)
    doc.saveas(b)
    _, evidence = _compare(a, b)
    assert evidence == {"status": "pending_confirmation", "reason": "ambiguous_landmarks"}


@pytest.mark.parametrize("case", [
    "mirror", "nonuniform", "different_units", "unknown_units", "nested", "spatial",
    "conflict", "local_cluster", "swapped", "missing_handle", "duplicate_handle",
    "bad_line", "arrow_array", "spatial_arrow",
])
def test_unreliable_correspondences_have_no_transform(tmp_path, case):
    a, b = tmp_path / "a.dxf", tmp_path / "b.dxf"
    doc = _drawing(units=0 if case == "unknown_units" else 4)
    space = doc.modelspace()
    holes = list(space)
    if case == "nested":
        doc.blocks.new("A").add_line((0, 0), (1, 2))
        doc.blocks.new("B").add_blockref("A", (0, 0))
        space.add_blockref("B", (3, 3))
    elif case == "local_cluster":
        space.add_lwpolyline([(0, 0), (2000, 0), (2000, 1000)])
    elif case == "spatial":
        holes[0].translate(0, 0, 1)
    elif case == "bad_line":
        space.add_line((0, 0), (0, 0))
    elif case in {"arrow_array", "spatial_arrow"}:
        dim = space.add_linear_dim((0, -12), (0, 0), (100, 0))
        dim.render()
        arrow = doc.blocks.get(dim.dimension.dxf.geometry).query("INSERT").first
        if case == "arrow_array":
            arrow.dxf.column_count = 2
        else:
            doc.blocks.get(arrow.dxf.name).add_line((0, 0, 1), (1, 0, 1))
    doc.saveas(a)
    if case == "mirror":
        for e in holes:
            x, y, _ = e.dxf.center
            e.dxf.center = (-x, y)
    elif case == "nonuniform":
        for e in holes:
            x, y, _ = e.dxf.center
            e.dxf.center = (2 * x, y)
    elif case == "conflict":
        for e in holes[:4]:
            e.translate(10, -5, 0)
    elif case == "swapped":
        p, q = holes[:2]
        p.dxf.center, q.dxf.center = q.dxf.center, p.dxf.center
    elif case == "different_units":
        doc.units = 6
    doc.saveas(b)
    if case in {"missing_handle", "duplicate_handle"}:
        original = b.read_text(encoding="utf-8")
        header = "  0\nCIRCLE\n  5\n"
        modified = original.replace(header + holes[0].dxf.handle + "\n",
                                    "  0\nCIRCLE\n" if case == "missing_handle"
                                    else header + holes[1].dxf.handle + "\n", 1)
        assert modified != original
        b.write_text(modified, encoding="utf-8")
        # Reading the same damaged file twice must not legitimize recovered IDs.
        a = b
    _expect_pending(a, b)


def test_bounded_residuals_still_count_all_entities_and_document_settings(tmp_path):
    a, b = tmp_path / "a.dxf", tmp_path / "b.dxf"
    doc = _drawing()
    labels = [doc.modelspace().add_text(f"N{i}").set_placement((i, 20)) for i in range(34)]
    doc.saveas(a)
    for label in labels:
        label.dxf.text += "-X"
    doc.header["$LTSCALE"] = 1.5
    doc.saveas(b)
    strict, evidence = _compare(a, b)
    assert len(strict["modified_handles"]) == len(labels)
    assert evidence["residual_count"] == 35
    assert evidence["truncated"] and len(evidence["residual_changes"]) == 32


def test_four_distinct_anchors_are_enough_and_global_style_changes_remain_visible(tmp_path):
    a, b = tmp_path / "a.dxf", tmp_path / "b.dxf"
    doc = _drawing(_CENTERS[:2])
    doc.modelspace().add_arc(_CENTERS[2], 3, 15, 85)
    doc.modelspace().add_line((72, 44), (88, 66))
    doc.saveas(a)
    for e in doc.modelspace():
        e.translate(1, 5, 0)
    doc.header["$LTSCALE"] = 1.5
    doc.saveas(b)
    _, evidence = _compare(a, b)
    assert evidence["landmarks"]["inlier_count"] == 4
    change, = evidence["residual_changes"]
    assert change["code"] == "drawing_scale_changed" and change["after"] == 1.5


@pytest.mark.parametrize("tolerance", [
    float("nan"), float("inf"), float("-inf"), 0, -1, False, True, "0.1", None, 10**400,
])
def test_invalid_tolerance_is_rejected_before_reading_files(tmp_path, tolerance):
    with pytest.raises(ValueError, match="tolerance"):
        compute_dxf_vector_diff(tmp_path / "a.dxf", tmp_path / "b.dxf", tolerance=tolerance)


def test_python_tolerance_accepts_large_positive_values(tmp_path):
    a = tmp_path / "a.dxf"
    _drawing().saveas(a)
    assert compute_dxf_vector_diff(a, a, tolerance=2)["summary"]["total_changed"] == 0


@pytest.mark.parametrize("failure", ["private_copy", "nonfinite_result"])
def test_optional_failure_preserves_strict_handles(tmp_path, monkeypatch, failure):
    from cad_skill_core.rendering import vector_registration

    a, b = tmp_path / "a.dxf", tmp_path / "b.dxf"
    doc = _drawing()
    doc.saveas(a)
    for e in doc.modelspace():
        e.translate(3, 2, 0)
    doc.saveas(b)

    def unavailable(*args):
        raise ValueError("unsupported legacy drawing")

    if failure == "private_copy":
        monkeypatch.setattr(vector_registration, "_project", unavailable)
    else:
        monkeypatch.setattr(vector_registration, "estimate_registration",
                            lambda *args, **kwargs: {"status": "estimated", "scale": math.nan})
    result, evidence = _compare(a, b)
    assert result["summary"]["modified"] == len(_CENTERS)
    assert evidence["status"] == "pending_confirmation"
