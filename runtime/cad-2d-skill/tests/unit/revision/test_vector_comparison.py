"""The optional geometry interpretation never replaces the strict DXF overlay."""

import json

import ezdxf
import pytest

from cad_skill_core.rendering.vector_scene import compute_dxf_vector_diff
from cad_skill_core.revision.common import sha256_file


def _drawing(path, centers, *, skip=0, units=4):
    doc = ezdxf.new("R2018")
    doc.units = units
    doc.layers.new("GEOM", dxfattribs={"color": 1})
    for _ in range(skip):
        doc.entitydb.next_handle()
    handles = [
        doc.modelspace().add_circle(p, 3.0, dxfattribs={"layer": "GEOM"}).dxf.handle for p in centers
    ]
    doc.saveas(path)
    return handles


def test_pure_renumbering_still_has_full_strict_overlay(tmp_path):
    a, b = tmp_path / "a.dxf", tmp_path / "b.dxf"
    points = [(0, 0), (10, 10), (23, 36)]
    ids_a = _drawing(a, points)
    ids_b = _drawing(b, points, skip=20)
    hashes = [sha256_file(a), sha256_file(b)]
    raw = compute_dxf_vector_diff(a, b)
    assert [sha256_file(a), sha256_file(b)] == hashes
    assert raw["summary"]["total_changed"] == 6
    assert raw["added_handles"] == ids_b and raw["deleted_handles"] == ids_a
    assert raw["preview_after_primitives"] and raw["ghost_before_primitives"]
    g = raw["geometry_comparison"]
    assert not g["registration"]["applied"]
    assert g["summary"]["total_changed"] == 0
    assert g["summary"]["reidentified"] == 3
    assert g["summary"]["untouched"] == 3
    assert [(r["before_handle"], r["after_handle"]) for r in g["reidentified"]] == list(zip(ids_a, ids_b))
    json.dumps(g, allow_nan=False)


def test_middle_deletion_with_reused_handles_has_one_geometric_difference(tmp_path):
    a, b = tmp_path / "a.dxf", tmp_path / "b.dxf"
    centers = [(x, 25) for x in range(0, 150, 10)]
    ids = _drawing(a, centers)
    _drawing(b, centers[:2] + centers[3:])
    raw = compute_dxf_vector_diff(a, b)
    assert raw["summary"]["modified"] == 12
    g = raw["geometry_comparison"]
    assert g["summary"]["total_changed"] == g["summary"]["deleted"] == 1
    assert g["changes"][0]["before"]["handle"] == ids[2]
    assert g["changes"][0]["before"]["position"] == [20, 25, 0]


def test_same_handle_displacements_are_not_registered_or_matched_away(tmp_path):
    a, b = tmp_path / "a.dxf", tmp_path / "b.dxf"
    _drawing(a, [(0, 0), (10, 0), (20, 0)])
    _drawing(b, [(10, 0), (20, 0), (30, 0)])
    raw = compute_dxf_vector_diff(a, b)
    g = raw["geometry_comparison"]
    assert g["summary"]["modified"] == raw["summary"]["modified"] == 3
    assert not g["registration"]["applied"]
    assert not g["reidentified"]
    assert all("position" in item["categories"] for item in g["changes"])
    assert all(item["after"]["position"][0] - item["before"]["position"][0] == 10 for item in g["changes"])


@pytest.mark.parametrize("units", [4, 6])
def test_duplicates_and_incompatible_units_cannot_claim_unique_correspondence(tmp_path, units):
    a, b = tmp_path / "a.dxf", tmp_path / "b.dxf"
    centers = [(25, 33)] * (2 if units == 4 else 1)
    _drawing(a, centers)
    _drawing(b, centers, skip=12, units=units)
    g = compute_dxf_vector_diff(a, b)["geometry_comparison"]
    assert not g["reidentified"]
    assert g["summary"]["total_changed"] > 0
    if units == 4:
        assert g["summary"]["ambiguous_groups"] == 1
        assert len(g["ambiguous_groups"][0]["after_handles"]) == 2
    else:
        assert any(r["code"] == "drawing_units_changed" for r in g["structural_changes"])


def test_table_and_named_paper_changes_are_separate_from_model_geometry(tmp_path):
    a, b = tmp_path / "a.dxf", tmp_path / "b.dxf"
    _drawing(a, [(33, 22)])
    doc = ezdxf.readfile(a)
    doc.layers.get("GEOM").dxf.color = 5
    doc.layout().add_line((0, 0), (25, 5))
    doc.saveas(b)
    raw = compute_dxf_vector_diff(a, b)
    assert raw["summary"]["total_changed"] == 0
    g = raw["geometry_comparison"]
    assert g["summary"]["structural"] == g["summary"]["total_changed"] == 2
    layer = next(x for x in g["structural_changes"] if x.get("layer") == "GEOM")
    assert layer["before"]["color_aci"] == 1 and layer["after"]["color_aci"] == 5
    paper = next(x for x in g["structural_changes"] if x.get("layout") == "Layout1")
    assert paper["handles"]


def test_labels_dimension_values_and_layer_assignment_have_distinct_evidence(tmp_path):
    a, b = tmp_path / "a.dxf", tmp_path / "b.dxf"
    doc = ezdxf.new("R2018")
    doc.units = 4
    msp = doc.modelspace()
    doc.layers.new("NOTES")
    label = msp.add_text("AX1")
    dim = msp.add_linear_dim(base=(0, -12), p1=(0, 0), p2=(100, 0))
    dim.render()
    doc.saveas(a)
    label.dxf.text = "AX2"
    label.dxf.layer = "NOTES"
    dim.dimension.dxf.text = "95"
    doc.saveas(b)
    g = compute_dxf_vector_diff(a, b)["geometry_comparison"]
    text = next(x for x in g["changes"] if "text" in x["categories"])
    assert "layer" in text["categories"]
    assert (text["before"]["text"], text["after"]["text"]) == ("AX1", "AX2")
    dimension = next(x for x in g["changes"] if "dimension_value" in x["categories"])
    assert dimension["after"]["text"] == "95"
    assert dimension["after"]["measurement"] == pytest.approx(100)


def test_detail_limits_leave_counts_and_strict_handles_complete(tmp_path):
    a, b = tmp_path / "a.dxf", tmp_path / "b.dxf"
    centers = [(x, 0) for x in range(150)]
    _drawing(a, centers)
    _drawing(b, centers, skip=300)
    raw = compute_dxf_vector_diff(a, b)
    g = raw["geometry_comparison"]
    assert len(raw["deleted_handles"]) == len(raw["added_handles"]) == 150
    assert g["truncated"] and g["summary"]["reidentified"] == 150
    assert len(g["reidentified"]) == g["detail_limit"] < 150


def test_a_stable_handle_among_coincident_circles_does_not_prove_unique_reidentification(tmp_path):
    a, b = tmp_path / "a.dxf", tmp_path / "b.dxf"
    _drawing(a, [(0, 0), (0, 0)])
    _drawing(b, [(0, 0), (0, 0)], skip=1)
    raw = compute_dxf_vector_diff(a, b)
    g = raw["geometry_comparison"]
    assert raw["summary"]["untouched"] == 1
    assert g["summary"]["ambiguous_groups"] == 1
    assert not g["reidentified"]
    assert g["summary"]["total_changed"] == 2


def test_shared_dimension_style_change_is_visible_without_entity_edits(tmp_path):
    a, b = tmp_path / "a.dxf", tmp_path / "b.dxf"
    _drawing(a, [(1, 2)])
    doc = ezdxf.readfile(a)
    doc.dimstyles.get("Standard").dxf.dimlfac = 5.0
    doc.saveas(b)
    raw = compute_dxf_vector_diff(a, b)
    assert raw["summary"]["total_changed"] == 0
    style, = raw["geometry_comparison"]["structural_changes"]
    assert style["code"] == "dimstyle_changed"
    assert style["after"]["dimlfac"] == 5.0


def test_ambiguous_reports_bound_both_group_and_nested_handle_lists(tmp_path):
    a, b = tmp_path / "a.dxf", tmp_path / "b.dxf"
    points = [(x, 5) for x in range(60) for _ in range(14)]
    _drawing(a, points)
    _drawing(b, points, skip=1000)
    g = compute_dxf_vector_diff(a, b)["geometry_comparison"]
    assert g["truncated"] and g["summary"]["ambiguous_groups"] == 60
    assert len(g["changes"]) == len(g["ambiguous_groups"]) == g["detail_limit"]
    assert not g["reidentified"] and g["summary"]["total_changed"] == 2 * len(points)
    assert all(len(group["before_handles"]) < group["before_count"] == 14 for group in g["ambiguous_groups"])


def test_changed_source_cannot_be_relabelled_with_a_new_hash(tmp_path, monkeypatch):
    from cad_skill_core.rendering import vector_comparison

    a, b = tmp_path / "a.dxf", tmp_path / "b.dxf"
    _drawing(a, [(0, 0)])
    _drawing(b, [(1, 2)])
    compare = vector_comparison.compare_original_geometry

    def change_during_comparison(*args, **kwargs):
        result = compare(*args, **kwargs)
        a.write_bytes(a.read_bytes() + b"\n")
        return result

    monkeypatch.setattr(vector_comparison, "compare_original_geometry", change_during_comparison)
    with pytest.raises(ValueError, match="changed"):
        compute_dxf_vector_diff(a, b)


def test_malformed_extra_evidence_cannot_suppress_the_strict_diff(tmp_path, monkeypatch):
    from cad_skill_core.rendering import vector_comparison

    a, b = tmp_path / "a.dxf", tmp_path / "b.dxf"
    _drawing(a, [(0, 0)])
    _drawing(b, [(1, 2)])

    def unavailable(*args, **kwargs):
        raise ValueError("invalid legacy table")

    monkeypatch.setattr(vector_comparison, "document_changes", unavailable)
    result = compute_dxf_vector_diff(a, b)
    assert result["summary"]["modified"] == 1
    assert result["geometry_comparison"]["status"] == "unverified"
