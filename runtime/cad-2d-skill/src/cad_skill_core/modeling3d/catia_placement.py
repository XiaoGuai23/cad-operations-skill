"""Cross-check explicit CATProduct and STL inputs without placing production geometry."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
import hashlib
from pathlib import Path
import re

import numpy as np

from .catia_product import _position_values, _read_snapshot, inspect_catia_product
from .catia_stl import UnpairedSTLEdges, fit_catia_stl_placement, read_catia_stl_segments


_TOLERANCE_MM = 1e-4


def _stl(path: Path):
    """Tie the evidence to a stable input, using only the supplied file."""
    if path.suffix.casefold() != ".stl" or not path.is_file():
        raise ValueError("Expected an explicit STL file")
    before = path.stat()
    segments = read_catia_stl_segments(path)
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    after = path.stat()
    if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
        raise ValueError("STL changed during cross-check")
    return segments, {"path": str(path), "sha256": digest, "bytes": after.st_size}


def _native_candidates(data: bytes, report: dict) -> dict[int, np.ndarray]:
    candidates = {}
    for record in report["transform_candidates"]:
        if record.get("record_owner_type") != "PRDBAGREP":
            continue
        offset = record["offset"]
        stop = offset + record["length"]
        raw = _position_values(data, offset, stop)
        if raw is None or raw[1] != stop or offset in candidates:
            raise ValueError("Inconsistent CATProduct position evidence")
        values = raw[0]
        pose = np.eye(4)
        pose[:3, :3] = np.asarray(values[:9]).reshape(3, 3).T
        pose[:3, 3] = values[9:]
        candidates[offset] = pose
    return candidates


def _segment_references(segments, counts: Counter) -> list[str]:
    """A CATIA export suffix may distinguish segments, never instance identities."""
    labels = {name for name, _ in segments}
    references = []
    for name, _ in segments:
        if name in counts:
            references.append(name)
            continue
        match = re.fullmatch(r"(.+)_([1-9][0-9]*)", name)
        if not match or match[1] not in labels or not 0 < int(match[2]) < counts[match[1]]:
            raise ValueError(f"STL segment name has no matching CATProduct reference: {name}")
        references.append(match[1])
    if Counter(references) != counts:
        raise ValueError("STL segment counts disagree with CATProduct instance counts")
    return references


def _document_aliases(instances, segments, document_labels):
    """Allow only exact STL labels tied to a uniquely identified CATPart document."""
    if not document_labels:
        return {}
    segment_labels = {name for name, _ in segments}
    native_labels = {name.casefold() for name in instances}
    by_document = defaultdict(set)
    for name, group in instances.items():
        for item in group:
            by_document[item.get("reference_document_id")].add(name)
    labels = Counter()
    for document, label in document_labels.items():
        if (not isinstance(document, str) or not re.fullmatch(r"[0-9a-f]{32}", document)
                or not isinstance(label, str) or not label.strip() or not label.isprintable()
                or any(char in label for char in "/\\:") or label in (".", "..")):
            raise ValueError("Expected a CATPart document ID and verified filename stem")
        if len(by_document[document]) != 1:
            raise ValueError("CATPart document labels must have a unique CATProduct correspondence")
        labels[label.casefold()] += 1
    # A user may rename or relocate a CATPart independently of the internal
    # document name. Never use its filename if native names already match.
    try:
        _segment_references(segments, Counter({name: len(group) for name, group in instances.items()}))
    except ValueError:
        pass
    else:
        return {}
    aliases = {}
    for document, label in document_labels.items():
        reference = next(iter(by_document[document]))
        if label == reference or label not in segment_labels:
            continue
        if labels[label.casefold()] != 1:
            raise ValueError("CATPart document labels must have a unique CATProduct correspondence")
        group = instances[reference]
        if not all(item.get("reference_document_id") == document and item.get("name_record_evidence")
                   and item.get("link_evidence") for item in group):
            raise ValueError("CATPart alias has incomplete or conflicting native document evidence")
        stem = re.sub(r"_[1-9][0-9]*$", "", label.casefold())
        if label.casefold() in native_labels or stem in native_labels:
            raise ValueError("CATPart alias conflicts with a native reference name")
        aliases[label] = {"reference_document_id": document, "reference_name": reference, "stl_label": label}
    folded = {name.casefold() for name in aliases}
    for label in folded:
        if re.sub(r"_[1-9][0-9]*$", "", label) in folded - {label}:
            raise ValueError("CATPart alias is ambiguous with an STL occurrence suffix")
    return aliases


def crosscheck_catia_placements(
    product_path: Path | str,
    assembly_stl: Path | str,
    part_stls: Sequence[Path | str],
    *,
    units: str,
    document_labels: dict[str, str] | None = None,
    _native_step_for: Callable[[str], Path] | None = None,
    _identity_display=None,
) -> dict:
    """Correlate positions by ordered mesh topology and transformed coordinates.

    Neither segment order, native record order nor input filenames imply a
    correspondence. Optional labels are CATPart filename stems keyed by
    document ID. Aliases require independent native checks before export.
    """
    if units != "mm":
        raise ValueError("Confirm units='mm' explicitly for all supplied STL files")
    product_path = Path(product_path)
    product = inspect_catia_product(product_path)
    data = _read_snapshot(product_path)
    if hashlib.sha256(data).hexdigest() != product["source_sha256"]:
        raise ValueError("CATProduct changed during cross-check")
    native = _native_candidates(data, product)
    instances = defaultdict(list)
    owners = defaultdict(list)
    for item in product["instances"]:
        definition = item["reference_name_candidate"]
        if not definition:
            raise ValueError("CATProduct has an instance without a reference candidate")
        instances[definition].append(item)
        if item.get("link_status") == "position_record":
            owners[item["position_offset"]].append(item)
    counts = Counter({ref: len(items) for ref, items in instances.items()})
    if not counts or set(counts) != {ref["name"] for ref in product["references"]}:
        raise ValueError("CATProduct reference names are incomplete")
    if isinstance(part_stls, (str, bytes)) or len(part_stls) != len(counts):
        raise ValueError("Supply exactly one local STL per CATProduct definition")
    segments, assembly_source = _stl(Path(assembly_stl))
    aliases = _document_aliases(instances, segments, document_labels)
    by_label = {name: name for name in counts}
    for label, alias in aliases.items():
        del by_label[alias["reference_name"]]
        by_label[label] = alias["reference_name"]
    label_counts = Counter({label: counts[name] for label, name in by_label.items()})
    references = [by_label[label] for label in _segment_references(segments, label_counts)]
    if len(segments) * len(native) > 100_000:
        raise ValueError("Too many native placement comparisons for offline cross-check")
    local_parts, sources = {}, {}
    remaining = sum(len(t) for _, t in segments)
    for path in part_stls:
        local, source = _stl(Path(path))
        # In a single-occurrence product the entire assembly could be a
        # renamed copy of the local export. Its identity fit proves nothing.
        if Path(path).samefile(assembly_stl) or source["sha256"] == assembly_source["sha256"]:
            raise ValueError("总装 STL 与零件 STL 必须提供独立证据，不能是同一文件或内容相同的副本。")
        if len(local) != 1:
            raise ValueError("A component STL must have exactly one segment")
        [(local_label, triangles)] = local
        name = by_label.get(local_label)
        if name is None or name in local_parts:
            raise ValueError(f"Unexpected or duplicate STL component name: {local_label}")
        remaining -= len(triangles) * counts[name]
        if remaining < 0:
            raise ValueError("Component STL triangle count exceeds assembly coverage")
        local_parts[name] = triangles
        sources[name] = source
    if remaining:
        raise ValueError("Component STL triangle counts disagree with the assembly")

    rows, matches = [], []
    multiplicity = Counter(item["name"] for item in product["instances"])
    vertex_budget = 30_000_000
    for index, ((label, target), definition) in enumerate(zip(segments, references, strict=True)):
        source = local_parts[definition]
        try:
            fit = fit_catia_stl_placement(source, target, tolerance_mm=_TOLERANCE_MM)
        except UnpairedSTLEdges:
            if _native_step_for is None:
                raise
            from .catia_trim_mesh import fit_split_trims

            fit = fit_split_trims(_native_step_for(definition), source, target, _TOLERANCE_MM)
        group = instances[definition]
        linked = {item["position_offset"] for item in group if item.get("link_status") == "position_record"}
        document_ids = {item["reference_document_id"] for item in group if item.get("reference_document_id")}
        all_linked = all(item.get("link_status") == "position_record" for item in group)
        allow_unbound = any(item.get("link_status", "unresolved") in ("unresolved", "document_only") for item in group)
        candidates = {}
        points, observed = source.reshape(-1, 3), target.reshape(-1, 3)
        for offset, pose in native.items():
            if offset not in linked and (offset in owners or not allow_unbound):
                continue
            rotation, translation = pose[:3, :3], pose[:3, 3]
            if np.linalg.norm(rotation @ points[0] + translation - observed[0]) > _TOLERANCE_MM:
                continue
            vertex_budget -= len(points)
            if vertex_budget < 0:
                raise ValueError("Too many overlapping native placement candidates")
            errors = np.linalg.norm(points @ rotation.T + translation - observed, axis=1)
            if errors.max() <= _TOLERANCE_MM:
                candidates[offset] = float(errors.max())
        if linked.intersection(candidates):
            candidates = {offset: error for offset, error in candidates.items() if offset in linked}
        conflict = None
        if len(document_ids) > 1:
            conflict = "different_reference_documents"
        elif any(offset not in native or len(owners[offset]) != 1 for offset in linked):
            conflict = "inconsistent_native_link"
        elif all_linked and not candidates:
            conflict = "native_position_disagrees_with_stl"
        if conflict:
            candidates.clear()
        matches.append(candidates)
        rows.append({
            "segment_index": index, "segment_name": label, "reference_name": definition,
            "part_stl_path": sources[definition]["path"],
            "instance_name": None, "link_status": "unresolved", "link_evidence": None,
            "instance_candidates": sorted(item["name"] for item in group),
            "reference_document_id": next(iter(document_ids)) if len(document_ids) == 1 else None,
            "name_record_evidence": None, "conflict": conflict,
            "linked_position_offsets": sorted(linked),
            "identity_error_mm": float(np.linalg.norm(points - observed, axis=1).max()),
            "native_candidate_offsets": sorted(candidates),
            "native_offset": None, "native_max_error_mm": None, "native_world_transform_4x4": None,
            **fit,
        })

    # A candidate shared by two identical placements cannot be assigned to either by order.
    claims = Counter(offset for options in matches for offset in options)
    matched = set()
    for row, options in zip(rows, matches, strict=True):
        group = instances[row["reference_name"]]
        identified = group[0] if len(group) == 1 else None
        if not options and not row["conflict"] and any(not claims[offset] for offset in row["linked_position_offsets"]):
            if row["identity_error_mm"] > _TOLERANCE_MM or not any(item.get("link_status") == "no_position_attribute" for item in group):
                row["conflict"] = "native_position_disagrees_with_stl"
        if row["conflict"]:
            row["evidence"] = "native_conflict"
            continue
        if len(options) == 1 and claims[next(iter(options))] == 1:
            offset, error = next(iter(options.items()))
            if offset in owners:
                identified = owners[offset][0]
            row.update(evidence="native_prdbagrep_and_stl", native_offset=offset,
                       native_max_error_mm=error, native_world_transform_4x4=native[offset].tolist())
            matched.add(offset)
        elif options:
            row["evidence"] = "ambiguous_native"
        elif row["identity_error_mm"] <= _TOLERANCE_MM:
            row["evidence"] = "stl_identity_only"
        else:
            row["evidence"] = "stl_only"
        if identified and identified.get("name_record_evidence") and multiplicity[identified["name"]] == 1:
            row.update(instance_name=identified["name"], name_record_evidence=identified["name_record_evidence"],
                       link_status=identified.get("link_status", "unresolved"), link_evidence=identified.get("link_evidence"))

    if _native_step_for is not None:
        from .catia_trim_mesh import verify_placed_trims

        for row in rows:
            if "local_trim_check" in row:
                target = segments[row["segment_index"]][1]
                row["native_placed_trim_check"] = verify_placed_trims(_native_step_for(row["reference_name"]), target, row)

    unresolved = sum(row["instance_name"] is None for row in rows)
    conflicts = sum(row["conflict"] is not None for row in rows)
    if _identity_display is not None and not (unresolved or conflicts or aliases) and len(native) == len(matched):
        for row in rows:
            detail = _identity_display.compare(row, local_parts, segments, sources, assembly_source)
            if detail:
                row["display_mesh_check"] = detail
    warnings = ["STL units are caller-confirmed. Native constraints, component links and parent frames require review."]
    if aliases:
        warnings.append("STL filename aliases require document, geometry and native position checks before export.")
    if unresolved:
        warnings.append("Some placements are definition-level only. Instance names are unresolved.")
    if conflicts:
        warnings.append("CATProduct links conflict with the supplied evidence. Conflicting placements are untrusted.")
    if len(matched) != len(rows):
        warnings.append("Some STL poses have no unique corroborating native PRDBAGREP position.")
    if len(native) != len(matched):
        warnings.append("Some native positions are unmatched or ambiguous.")
    return {
        "schema": "catia-placement-crosscheck/v1", "status": "partial",
        "assembly_ready": False, "review_required": True, "units": units,
        "assembly_name": product["assembly_name"], "tolerance_mm": _TOLERANCE_MM,
        "sources": {
            "product": {"path": str(product_path), "sha256": product["source_sha256"], "bytes": len(data)},
            "assembly_stl": assembly_source, "part_stls": sources,
        },
        "instance_count": len(rows), "reference_count": len(counts),
        "native_candidate_count": len(native), "native_match_count": len(matched),
        "native_conflict_count": conflicts,
        "native_link_match_count": sum(row["link_status"] == "position_record" and row["native_offset"] is not None for row in rows),
        "native_instance_match_count": sum(row["instance_name"] is not None and row["native_offset"] is not None for row in rows),
        "identity_only_count": sum(row["evidence"] == "stl_identity_only" for row in rows),
        "unresolved_instance_count": unresolved,
        "unmatched_native_offsets": sorted(set(native) - matched),
        **({"label_aliases": list(aliases.values())} if aliases else {}),
        "placements": rows, "warnings": warnings,
    }
