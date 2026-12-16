"""Screen an explicit CATProduct/STEP pair using names and provable flat groupings."""

from __future__ import annotations

from collections import Counter, defaultdict
from math import isfinite
import re
import unicodedata


def _label(value: object) -> str:
    """Compare whole labels, excluding paths and common automatic placeholders."""
    if not isinstance(value, str):
        return ""
    label = " ".join(unicodedata.normalize("NFKC", value).casefold().split())
    if "/" in label or "\\" in label or not label.isprintable():
        return ""
    label = re.sub(r"\.(?:catproduct|catpart|step|stp)$", "", label).strip()
    if (not any(ch.isalnum() for ch in label)
            or re.fullmatch(r"#\d+|\d{1,2}", label)
            or re.fullmatch(r"(?:product|assembly|part|instance|nauo|unnamed|unknown|装配体|零件|产品)"
                            r"(?:[ ._-]*\d[\d ._-]*)?", label)):
        return ""
    return label


def _check_flat_groups(native_items: list, assembly: dict, parts: dict) -> int:
    """Require one unambiguous STEP definition per native document.

    STEP identifiers are local to the file. Check the grouping induced by the
    native links instead of comparing the identifiers themselves. A copied
    list of instance labels is insufficient to establish a correspondence.
    """
    native_groups = defaultdict(list)
    for item in native_items:
        native_groups[item["reference_document_id"]].append(item)
    counts = Counter(row["definition_id"] for row in assembly["occurrences"])
    if (len(assembly["occurrences"]) != len(native_items)
            or set(counts) != set(parts) or len(native_groups) != len(parts)
            or any(row["quantity"] != counts[row["definition_id"]] for row in assembly["bom_rows"])):
        raise ValueError("CATProduct 与配套 STEP 的零件分组或数量不一致。")
    labels, instances = defaultdict(set), defaultdict(set)
    for definition, names in parts.items():
        for name in names:
            labels[name].add(definition)
    for row in assembly["occurrences"]:
        name = _label(row.get("instance_name"))
        if name:
            instances[name].add(row["definition_id"])
    used = set()
    for group in native_groups.values():
        names = {_label(item["reference_name_candidate"]) for item in group}
        if len(names) != 1 or not (options := labels.get(next(iter(names)))):
            raise ValueError("CATProduct 与配套 STEP 无法逐一核对零件名称。")
        candidates = {key for key in options if counts[key] == len(group)}
        if not candidates:
            raise ValueError("CATProduct 与配套 STEP 的同名零件数量不一致。")
        for item in group:
            match = instances.get(_label(item["name"]))
            if match:
                candidates.intersection_update(match)
        if len(candidates) != 1 or used.intersection(candidates):
            raise ValueError("CATProduct 与配套 STEP 的零件分组存在歧义或冲突。")
        used.update(candidates)
    return len(used)


def _compare_linked_translations(native: dict, occurrences: list) -> dict:
    """Flag potential wrong revisions without interpreting candidate poses.

    Only uniquely named flat occurrences with one independently linked record
    can be compared. A change in export frame or units is indistinguishable
    from a change in placement here. Do not use these numbers to place parts.
    """
    records, by_name = defaultdict(list), defaultdict(list)
    items = native["instances"]
    for record in native.get("transform_candidates", ()):
        records[record.get("offset")].append(record)
    for item in items:
        by_name[_label(item.get("name"))].append(item)
    offsets = Counter(item.get("position_offset") for item in items)
    step_names = [_label(o.get("instance_name")) for o in occurrences]
    counts = Counter(step_names)
    limit = 1e-4
    deltas = {}
    for index, name in enumerate(step_names):
        if not name or counts[name] != 1 or len(by_name[name]) != 1:
            continue
        item = by_name[name][0]
        offset = item.get("position_offset")
        if (offset is None or offsets[offset] != 1 or item.get("link_status") != "position_record"
                or len(records[offset]) != 1):
            continue
        record = records[offset][0]
        if (record.get("record_owner_type") != "PRDBAGREP" or not record.get("instance_bound")
                or record.get("owner_header_offset") is None
                or record["owner_header_offset"] != item["link_evidence"].get("bag_header_offset")):
            continue
        occurrence = occurrences[index]
        matrix = occurrence.get("world_transform_4x4")
        values = record.get("last_three_scalars") or []
        if (occurrence.get("transform_status") != "declared" or matrix is None or len(values) != 3
                or len(matrix) != 4 or any(len(r) != 4 for r in matrix)):
            continue
        components = [abs(value - matrix[i][3]) for i, value in enumerate(values)]
        if all(map(isfinite, components)):
            deltas[index] = max(components)
    different = [i for i, delta in deltas.items() if delta > limit]
    return {
        "status": ("difference_requires_review" if different else
                   "coincident_candidates" if deltas else "not_comparable"),
        "compared_count": len(deltas), "uncompared_count": len(items) - len(deltas),
        "differing_occurrence_indices": different, "placement_verified": False,
        "max_component_delta_assuming_mm": max(deltas.values(), default=None),
        "limit_assuming_mm": limit,
        "limitations": ["仅假设原生平移候选值与 STEP 同坐标系且单位均为毫米。未核实单位、坐标系和旋转。"],
    }


def check_product_structure(source_info: dict, assembly: dict) -> None:
    """Mutate the import report and raise ValueError for an unsupported pairing.

    A V5 name dictionary can omit occurrences or name entire subassemblies.
    STEP expands each leaf path. Counts are comparable only with full links
    on both sides of a flat assembly and cannot establish identity on their own.
    """
    native = source_info.get("product_preflight") or {}
    assembly = assembly or {}
    roots = {_label(name) for name in assembly.get("root_names", [])}
    roots.add(_label(assembly.get("root_name")))
    root = _label(native.get("assembly_name"))
    root_match = bool(root and root in roots)
    references = {_label(ref.get("name")) for ref in native.get("references", [])} - {""}
    instances = {_label(item.get("name")) for item in native.get("instances", [])} - {""}
    parts = {}
    instance_parts = defaultdict(set)
    step_instances = set()
    for row in assembly.get("bom_rows", []):
        labels = {_label(row.get("part_name")), _label(row.get("part_number"))} - {""}
        parts[row["definition_id"]] = labels
        for name in row.get("instance_names", []):
            instance_parts[_label(name)].update(labels)
    for occurrence in assembly.get("occurrences", []):
        name = _label(occurrence.get("instance_name"))
        instance_parts[name].update(parts.get(occurrence.get("definition_id"), ()))
        # Only use intermediate instance labels when path segment boundaries
        # agree with the STEP edge path. A slash in a label is ambiguous.
        path = (occurrence.get("path") or "").split("/")
        if (len(path) == 1 + len(occurrence.get("occurrence_path", []))
                and _label(path[0]) in roots and _label(path[-1]) == name):
            step_instances.update(_label(segment) for segment in path[1:-1])
    step_instances.update(instance_parts)
    step_instances.discard("")
    step_parts = {label for labels in parts.values() for label in labels}
    matched_refs = references & step_parts
    matched_instances = instances & step_instances
    # An instance and a definition may both exist but be paired the other
    # way around. Report only explicit contradictions between known labels.
    conflicts = 0
    paired = set()
    for item in native.get("instances", []):
        name = _label(item.get("name"))
        ref = _label(item.get("reference_name_candidate"))
        if name in matched_instances and ref in matched_refs and instance_parts.get(name):
            if ref in instance_parts[name]:
                paired.add(name)
            else:
                conflicts += 1

    basis = []
    if root_match:
        basis.append("assembly_name")
    if matched_refs:
        basis.append("part_name_or_number")
    if matched_instances:
        basis.append("instance_name")
    if paired:
        basis.append("instance_reference_pair")
    summary = {
        "status": "rejected", "review_required": True, "basis": basis,
        "root_name_match": root_match, "matched_reference_count": len(matched_refs),
        "matched_instance_count": len(matched_instances), "matched_pair_count": len(paired),
        "conflicting_pair_count": conflicts, "step_leaf_count": assembly.get("total_leaf_instances", 0),
        "geometry_verified": False, "revision_verified": False,
        "limitations": ["仅核对名称，未验证几何、实例位置或文件版本。请确认 STEP 来自同一版 CATProduct。"],
    }
    source_info["review_required"] = True
    source_info["structure_check"] = summary
    if not assembly.get("structure_complete") or not parts or not assembly.get("occurrences"):
        raise ValueError("CATProduct 配套 STEP 的装配结构不完整，无法核对。")
    if conflicts:
        raise ValueError("CATProduct 与配套 STEP 中的实例和零件对应关系冲突。")
    # Restrict count checks to flat assemblies with a verified native object
    # and external link for every occurrence. Dictionary entries alone can
    # describe intermediate products, which need not equal the STEP leaves.
    native_items = native.get("instances", [])
    linked_flat = bool(native_items) and (
        native.get("name_record_pair_count") == native.get("reference_document_id_count") == len(native_items)
        and all(item.get("link_evidence") and item.get("reference_document_id") for item in native_items)
        and all(len(row.get("occurrence_path", [])) == 1 for row in assembly["occurrences"])
    )
    if linked_flat:
        summary["native_linked_instances"] = len(native_items)
        if len(native_items) != assembly["total_leaf_instances"]:
            raise ValueError("CATProduct 与配套 STEP 的平级装配实例数不一致。")
        summary["matched_document_groups"] = _check_flat_groups(native_items, assembly, parts)
        basis.extend(["linked_occurrence_count", "linked_document_groups"])
        summary["limitations"] = ["已核对名称、分组及数量。几何、实例位置和版本仍需独立核对。"]
        comparison = _compare_linked_translations(native, assembly["occurrences"])
        summary["translation_comparison"] = comparison
        if comparison["differing_occurrence_indices"]:
            warning = "CATProduct 平移候选值与配套 STEP 不一致，请复核装配版本、坐标系、单位和位置。"
            summary["limitations"].append(warning)
            source_info.setdefault("warnings", []).append(warning)
    # A renamed assembly needs independent component evidence. One common
    # fastener or a coincident quantity cannot identify an assembly.
    instance_families = {re.sub(r"\.\d+$", "", name) for name in matched_instances}
    if not (root_match and (matched_refs or matched_instances)
            or len(matched_refs) >= 2 or len(instance_families) >= 2):
        raise ValueError("CATProduct 与配套 STEP 缺少足够的装配名、零件名或实例名匹配依据。")
    summary["status"] = "name_match"
