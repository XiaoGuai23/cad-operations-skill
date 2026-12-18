"""The extra display screen neither assigns parts nor relaxes the CGR reader."""

from hashlib import sha256
import struct

import numpy as np
import pytest

from cad_skill_core.modeling3d import catia_cgr as cgr
from cad_skill_core.modeling3d.catia_identity_display import IdentityDisplay
from tests.unit.modeling3d.test_catia_cgr import _tetrahedron


def _item():
    return dict(name="A.1", reference_document_id="00" * 15 + "01",
                name_record_evidence={"header_offset": 100}, position_offset=None,
                link_status="no_position_attribute", link_evidence=dict(
                    instance_object_id=4, bag_object_id=5, shape_object_id=6, link_offsets=[1000, 1100, 1200]))


def _case(fault="", *, wrong_doc=False):
    item = _item()
    screen = IdentityDisplay.for_product({"instances": [item]})
    data = _tetrahedron(fault)
    part = dict(document_id="a" * 32 if wrong_doc else item["reference_document_id"],
                source_sha256=sha256(data).hexdigest())
    screen.observe(part, data)
    row = dict(item, instance_name="A.1", reference_name="A", evidence="stl_identity_only", conflict=None,
               native_world_transform_4x4=None, native_offset=None, segment_index=1)
    _, raw = cgr.parse_cgr(_tetrahedron())
    tri = raw["xyz"][raw["triangles"]]
    return screen, row, {"A": tri}, [("B", tri[:1]), ("A", tri.copy())]


def _check(screen, row, local, segments):
    return screen.compare(row, local, segments, {"A": {"sha256": "a"*64}}, {"sha256": "b"*64})


def test_positive_keeps_segment_index_and_evidence():
    args = _case()
    result = _check(*args)
    assert result["segment_index"] == 1 and result["body_tag"] == 9876
    assert result["cgr_topology"] == "checked"
    assert result["status"] == "exact_ordered_match"
    assert result["review_required"] and not result["native_position_verified"]
    assert args[1]["native_world_transform_4x4"] is None and args[1]["evidence"] == "stl_identity_only"


@pytest.mark.parametrize("change", [
    {"link_status": "document_only"}, {"position_offset": 1221}, {"name_record_evidence": None},
    {"link_evidence": None}, {"reference_document_id": None}, {"link_status": "position_record"},
])
def test_incomplete_ownership_or_native_pose_is_not_eligible(change):
    assert IdentityDisplay.for_product({"instances": [dict(_item(), **change)]}) is None


def test_repeated_document_multiple_missing_and_substitution():
    item = _item()
    other = dict(item, name="A.2", position_offset=1000, link_status="position_record")
    assert IdentityDisplay.for_product({"instances": [item, other]}) is None
    assert IdentityDisplay.for_product({"instances": [item, dict(item, name="B.1", reference_document_id="f"*32)]}) is None
    assert not _check(*_case(wrong_doc=True))


@pytest.mark.parametrize("change", [
    {"instance_name": "A.2"}, {"reference_document_id": "a"*32}, {"link_evidence": {"bag_object_id": 8}},
    {"native_offset": 1000}, {"native_world_transform_4x4": np.eye(4).tolist()},
    {"conflict": "native_conflict"}, {"evidence": "native_prdbagrep_and_stl"},
    {"evidence": "stl_only"}, {"link_status": "document_only"}, {"local_trim_check": {}},
])
def test_wrong_instance_and_uncertain_fit_cannot_provide_evidence(change):
    screen, row, local, segments = _case()
    assert not _check(screen, dict(row, **change), local, segments)


@pytest.mark.parametrize("fault", [
    "nonfinite", "index", "two_bodies", "trailing", "product", "ambiguous", "hidden",
    "winding", "degenerate",
])
def test_malformed_display_and_mismatching_order(fault):
    assert not _check(*_case(fault))
    with pytest.raises(ValueError):
        cgr.parse_cgr(_tetrahedron(fault))


def test_cached_triangles_never_enable_a_failed_cgr_topology():
    result = _check(*_case("same_face"))
    assert result["cgr_topology"] == "unverified" and not result["analytic_geometry_verified"]
    assert result["review_required"] and not result["native_position_verified"]
    with pytest.raises(ValueError, match="one-sided edge"):
        cgr.parse_cgr(_tetrahedron("same_face"))


@pytest.mark.parametrize("fault", ["local", "assembly", "both", "reverse", "repeat_part", "repeat_segment"])
def test_even_sub_tolerance_and_ambiguous_meshes_are_excluded(fault):
    screen, row, local, segments = _case()
    if fault in {"local", "both"}:
        local["A"] += 1e-6
    if fault in {"assembly", "both"}:
        segments[1][1][:] += 1e-6
    if fault == "reverse":
        segments[1] = ("A", local["A"][:, ::-1])
    if fault == "repeat_part":
        local["Other"] = local["A"][::-1]
    if fault == "repeat_segment":
        segments.append(("A_1", local["A"].copy()))
    assert not _check(screen, row, local, segments)


@pytest.mark.parametrize("limit", ["_MAX_PART", "_MAX_CONTAINER", "_MAX_DIRECTORY",
                                   "_MAX_LINES", "_MAX_INDICES", "_MAX_TRIANGLES"])
def test_same_packet_bounds_as_full_reader(monkeypatch, limit):
    item = _item()
    screen = IdentityDisplay.for_product({"instances": [item]})
    monkeypatch.setattr(cgr, limit, 2)
    screen.observe({"document_id": item["reference_document_id"], "source_sha256": "b"*64}, _tetrahedron())
    assert screen.mesh is None


@pytest.mark.parametrize("error", [struct.error, OverflowError, IndexError, KeyError, ValueError])
def test_full_graph_exception_does_not_abort_preflight(monkeypatch, error):
    item = _item()
    screen = IdentityDisplay.for_product({"instances": [item]})
    def broken(data):
        raise error("damaged graph")

    monkeypatch.setattr(cgr, "parse_cgr", broken)
    screen.observe({"document_id": item["reference_document_id"], "source_sha256": "a"*64}, _tetrahedron())
    if screen.mesh is not None:
        assert screen.summary["cgr_topology"] == "unverified"


@pytest.mark.parametrize("fault", ["negative", "nan", "infinite"])
def test_invalid_display_reader_output_fails_closed(monkeypatch, fault):
    item = _item()
    screen = IdentityDisplay.for_product({"instances": [item]})
    read_xyz, read_faces = cgr._positions, cgr._facets

    def bad_xyz(reader):
        xyz, scalar = read_xyz(reader)
        if fault != "negative":
            xyz[0, 0] = np.nan if fault == "nan" else np.inf
        return xyz, scalar

    def bad_faces(reader):
        facets, normals = read_faces(reader)
        if fault == "negative":
            facets[0][0, 0] = -1
        return facets, normals

    monkeypatch.setattr(cgr, "_positions", bad_xyz)
    monkeypatch.setattr(cgr, "_facets", bad_faces)
    screen.observe({"document_id": item["reference_document_id"], "source_sha256": "a"*64}, _tetrahedron())
    assert screen.mesh is None
