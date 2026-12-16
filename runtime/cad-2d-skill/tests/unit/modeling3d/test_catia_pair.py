"""Pairing tests use synthetic name records and locally generated STEP models."""

from copy import deepcopy
import struct

import pytest

from cad_skill_core.modeling3d.catia_pair import check_product_structure
from cad_skill_core.modeling3d.catia_product import inspect_catia_product
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D
from cad_skill_core.modeling3d.projected_assembly import inspect_projected_assembly
from cad_skill_core.modeling3d.step_xcaf import export_xcaf_step_assembly


def _native(tmp_path, root, *labels):
    words = ["ASMPRODUCT", root, "_PartNumber", "_Reps", *labels, "IsRoot"]
    table = b"".join(bytes([len(token) + 1]) + token for token in (s.encode() for s in words))
    payload = b"\x7c\x02" + struct.pack("<I", 6 + len(table)) + table + b"\x34\x0aCATProduct\x9f"
    path = tmp_path / "same.CATProduct"
    path.write_bytes(b"V5_CFV2\0" + struct.pack(">II", len(payload) + 16, 12) + payload
                     + struct.pack(">I", 12) + b"CB__END\0")
    return {"product_preflight": inspect_catia_product(path)}


@pytest.fixture
def assembly(tmp_path):
    mesh = build_solid_mesh(Box3D(kind="box", width=6, depth=8, height=2, source_id="s"))
    step = export_xcaf_step_assembly(
        tmp_path / "same.step", root_name="Clamp ２",
        parts={"A": {"name": "座板", "mesh": mesh}, "B": {"name": "Lever", "mesh": mesh}},
        subassemblies={"Jaw": [
            {"target": "A", "instance_name": "座板.1"},
            {"target": "B", "instance_name": "Lever.1", "translate": (12, 0, 0)},
        ]},
        root_occurrences=[{"target": "Jaw", "instance_name": "Jaw.1"},
                          {"target": "Jaw", "instance_name": "Jaw.2", "translate": (0, 16, 0)}],
    )
    return inspect_projected_assembly(step)


def test_nested_instances_are_not_leaf_counts(tmp_path, assembly):
    source = _native(tmp_path, "clamp 2", "Jaw", "Jaw.1")
    check_product_structure(source, assembly)
    summary = source["structure_check"]
    assert summary["status"] == "name_match"
    assert summary["basis"] == ["assembly_name", "instance_name"]
    assert summary["step_leaf_count"] == 4 and summary["matched_instance_count"] == 1
    assert summary["review_required"] and source["review_required"]
    assert not summary["geometry_verified"] and not summary["revision_verified"]
    assert "instances" not in summary and "occurrences" not in summary


def test_renamed_root_with_independent_reference_matches(tmp_path, assembly):
    source = _native(tmp_path, "Different root", "座板", "座板.1", "Lever", "Lever.1")
    before = deepcopy(assembly)
    check_product_structure(source, assembly)
    assert assembly == before
    summary = source["structure_check"]
    assert not summary["root_name_match"] and summary["matched_pair_count"] == 2
    assert summary["matched_reference_count"] == 2 and summary["review_required"]


def test_matching_product_number_with_new_display_name(tmp_path, assembly):
    source = _native(tmp_path, "Clamp 2", "PL-700", "PL-700.4")
    assembly["bom_rows"][0]["part_number"] = "pl-700"
    check_product_structure(source, assembly)
    assert source["structure_check"]["matched_reference_count"] == 1


@pytest.mark.parametrize(("root", "tokens"), [
    ("Clamp 2", ["Pin", "Pin.1", "Pin.2", "Pin.3", "Pin.4"]),
    ("Different", ["Lever", "Lever.1"]),
    ("Different", ["Jaw", "Jaw.1", "Jaw.2"]),
    ("Clamp 2", ["Lever-Pin", "Lever-Pin.1"]),
    ("Product1", []),
])
def test_reject_same_filename_quantity_substring_or_isolated_match(tmp_path, assembly, root, tokens):
    source = _native(tmp_path, root, *tokens)
    with pytest.raises(ValueError, match="CATProduct.*STEP"):
        check_product_structure(source, assembly)
    assert source["structure_check"]["status"] == "rejected"
    assert source["structure_check"]["review_required"]


def test_reject_exchanged_references_even_when_all_labels_exist(tmp_path, assembly):
    source = _native(tmp_path, "Clamp 2", "座板", "座板.1", "Lever", "Lever.1")
    first, second = assembly["bom_rows"]
    for key in ("part_number", "part_name"):
        first[key], second[key] = second[key], first[key]
    with pytest.raises(ValueError, match="冲突"):
        check_product_structure(source, assembly)
    assert source["structure_check"]["conflicting_pair_count"] == 2


def test_reject_incomplete_step_and_missing_preflight(tmp_path, assembly):
    source = _native(tmp_path, "Clamp 2", "Lever", "Lever.1")
    with pytest.raises(ValueError, match="不完整"):
        check_product_structure(source, {**assembly, "structure_complete": False})
    with pytest.raises(ValueError, match="CATProduct.*STEP"):
        check_product_structure({}, assembly)


def _linked_groups():
    leaves = [("Pin", "Pin.1"), ("Pin", "Pin.2"), ("Base", "Base.1")]
    native = {
        "assembly_name": "Clamping tool", "name_record_pair_count": 3, "reference_document_id_count": 3,
        "references": [{"name": "Pin"}, {"name": "Base"}],
        "instances": [{"name": label, "reference_name_candidate": part,
                       "reference_document_id": ("a" if part == "Pin" else "b") * 32,
                       "link_evidence": {"connector": index}} for index, (part, label) in enumerate(leaves)],
    }
    return {"product_preflight": native}


def _flat_step(groups):
    bom, vertices = [], []
    for i, (part, labels) in enumerate(groups):
        bom.append({"definition_id": i, "part_name": part, "quantity": len(labels), "instance_names": labels})
        for name in labels:
            vertices.append({"definition_id": i, "instance_name": name, "occurrence_path": [str(len(vertices))]})
    return {"structure_complete": True, "root_name": "Clamping tool", "total_leaf_instances": len(vertices),
            "bom_rows": bom, "occurrences": vertices}


def test_linked_flat_assembly_checks_groups_even_when_instances_are_renamed():
    source = _linked_groups()
    check_product_structure(source, _flat_step([("Base", ["B"]), ("Pin", ["P1", "P2"])]))
    check = source["structure_check"]
    assert check["matched_document_groups"] == 2 and check["native_linked_instances"] == 3
    assert check["review_required"] and not check["geometry_verified"]


@pytest.mark.parametrize(("groups", "reason"), [
    ([("Pin", ["Pin.1"]), ("Base", ["Base.1"])], "实例数"),
    ([("Dummy", ["Pin.1", "Pin.2", "Base.1"])], "分组"),
    ([("Pin", ["one"]), ("Base", ["two", "three"])], "同名零件数量"),
    ([("Pin", ["Pin.1", "Pin.2"]), ("Other", ["Base.1"])], "逐一核对"),
    ([("Pin", ["Pin.1"]), ("Pin", ["Pin.2"]), ("Base", ["Base.1"])], "分组"),
])
def test_reject_copied_names_or_partial_coverage_in_fully_linked_flat_pair(groups, reason):
    source = _linked_groups()
    with pytest.raises(ValueError, match=reason):
        check_product_structure(source, _flat_step(groups))
    assert source["structure_check"]["status"] == "rejected"


def _positioned_pair():
    source = _linked_groups()
    native = source["product_preflight"]
    native["transform_candidates"] = []
    assembly = _flat_step([("Pin", ["Pin.2", "Pin.1"]), ("Base", ["Base.1"])])
    for i, item in enumerate(native["instances"][:2]):
        item.update(link_status="position_record", position_offset=200 + i)
        item["link_evidence"]["bag_header_offset"] = 100 + i
        native["transform_candidates"].append({
            "offset": 200 + i, "owner_header_offset": 100 + i, "record_owner_type": "PRDBAGREP",
            "instance_bound": True, "last_three_scalars": [3.5 + i, -5, 1],
        })
    for j, occurrence in enumerate(assembly["occurrences"]):
        occurrence.update(transform_status="declared", world_transform_4x4=[
            [1, 0, 0, 4.5 - j], [0, 1, 0, -5], [0, 0, 1, 1], [0, 0, 0, 1],
        ])
    return source, assembly


def test_paired_position_evidence_requires_unique_names_and_bound_offsets():
    source, assembly = _positioned_pair()
    before = deepcopy(assembly)
    check_product_structure(source, assembly)
    assert before == assembly
    comparison = source["structure_check"]["translation_comparison"]
    assert comparison["status"] == "coincident_candidates"
    assert comparison["compared_count"] == 2 and comparison["uncompared_count"] == 1
    assert comparison["max_component_delta_assuming_mm"] == 0
    assert not comparison["placement_verified"]
    assert not source["structure_check"]["geometry_verified"]


def test_same_names_and_quantities_but_different_positions_raise_a_review_warning():
    source, assembly = _positioned_pair()
    assembly["occurrences"][1]["world_transform_4x4"][0][3] += 500
    check_product_structure(source, assembly)
    comparison = source["structure_check"]["translation_comparison"]
    assert comparison["status"] == "difference_requires_review"
    assert comparison["max_component_delta_assuming_mm"] == 500
    assert comparison["differing_occurrence_indices"] == [1]
    assert source["review_required"] and any("平移" in s for s in source["warnings"])


@pytest.mark.parametrize("issue", ["duplicate", "owner", "ambiguous_name", "unbound", "unknown_step"])
def test_incomplete_evidence_never_becomes_a_matched_translation(issue):
    source, assembly = _positioned_pair()
    records = source["product_preflight"]["transform_candidates"]
    if issue == "duplicate":
        records.append(dict(records[0]))
    elif issue == "owner":
        records[0]["owner_header_offset"] += 1
    elif issue == "ambiguous_name":
        assembly["occurrences"][0]["instance_name"] = "Pin.1"
    elif issue == "unbound":
        records[0]["instance_bound"] = False
    else:
        assembly["occurrences"][1]["transform_status"] = "unknown"
    check_product_structure(source, assembly)
    comparison = source["structure_check"]["translation_comparison"]
    assert comparison["compared_count"] == (0 if issue == "ambiguous_name" else 1)
    assert not comparison["placement_verified"]
