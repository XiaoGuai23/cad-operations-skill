"""Definition-bound STEP parts lists and world-space geometry for sheet projection."""

from __future__ import annotations

from collections import Counter, defaultdict
import csv
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

from cad_skill_core.fonts.metrics import measure_text_width_mm

from . import step_xcaf as xc
from .exporters import _apply_world_matrix_to_tris, _tessellate_step_parts_via_ocp, read_assembly_step_parts
from .mesh_kernel import SolidMesh3D
from .step_integrity import valid_step_axis_3d


def build_assembly_table(report: dict, *, max_rows: int = 6) -> list[dict]:
    """Return a complete numbered sheet table or defer to the full CSV/JSON."""
    rows = report["bom_rows"]
    if not report["structure_complete"] or not 0 < len(rows) <= max_rows:
        return []
    if len(rows) != report["unique_part_count"] or len({r["definition_id"] for r in rows}) != len(rows):
        return []
    result = []
    for index, row in enumerate(rows, 1):
        quantity = row["quantity"]
        if row["item_no"] != index or type(quantity) is not int or quantity <= 0:
            return []
        # Preserve the STEP definition even where both product name and number coincide.
        fields = dict.fromkeys((row["part_name"], row["part_number"]))
        description = " ".join([field for field in fields if field] + [row["definition_id"]])
        material = row["material"]
        # GB/T normal text is 3.5 mm. Leave clearance inside the 86/26/50 mm cells.
        for value, limit in ((description, 76), (str(quantity), 20), (material or "—", 40)):
            if not value.isprintable() or "%%" in value or "\\U+" in value:
                return []
            if measure_text_width_mm(value, 3.5) > limit:
                return []
        result.append({"item": description, "quantity": quantity, "material": material, "source_id": "hlr-3d-src"})
    return result if sum(item["quantity"] for item in result) == report["total_leaf_instances"] else []


def _args(entities, number, kind):
    return next((args for name, args in xc._iter_step_subentities(entities.get(number, ""))
                 if name == kind or (kind == "PRODUCT_DEFINITION_FORMATION" and name.startswith(kind))), [])


def _ref(args, index):
    return xc._parse_step_ref_arg(args[index]) if len(args) > index else None


def _product(entities, definition):
    formation = _ref(_args(entities, definition, "PRODUCT_DEFINITION"), 2)
    product = _ref(_args(entities, formation, "PRODUCT_DEFINITION_FORMATION"), 2)
    fields = _args(entities, product, "PRODUCT")
    if len(fields) < 2:
        return None, None
    return tuple((xc._decode_step_str_arg(field) or "").strip() or None for field in fields[:2])


def _placement_record(entities, relationship, edge, shapes):
    """The fallback reader substitutes identity for missing transforms. Require explicit axes."""
    link = _args(entities, relationship, "REPRESENTATION_RELATIONSHIP_WITH_TRANSFORMATION")
    pair = _args(entities, relationship, "REPRESENTATION_RELATIONSHIP")
    if not link or len(pair) < 4:
        return False
    ends = {_ref(pair, 2), _ref(pair, 3)}
    if len(ends) != 2 or any(not ends.intersection(shapes.get(edge[k], ())) for k in ("parent_pdef", "child_pdef")):
        return False
    transform = _args(entities, xc._parse_step_ref_arg(link[-1]), "ITEM_DEFINED_TRANSFORMATION")
    return len(transform) == 4 and all(valid_step_axis_3d(entities, _ref(transform, i)) for i in (2, 3))


def _rigid_placement(matrix):
    """The XCAF reports round coefficients to six decimals."""
    pose = np.asarray(matrix)
    if (pose.shape != (4, 4) or pose.dtype.kind not in "iuf" or not np.isfinite(pose).all()
            or not np.array_equal(pose[3], [0, 0, 0, 1])):
        return False
    rotation = pose[:3, :3].astype(float)
    return (np.max(np.abs(rotation)) <= 1.000001
            and np.max(np.abs(rotation.T @ rotation - np.eye(3))) <= 5e-6
            and abs(np.linalg.det(rotation) - 1.0) <= 5e-6)


def _definition_paths(edges):
    """Follow the validated STEP graph in the Python reader's stable entity-ID order."""
    children = defaultdict(list)
    child_ids = set()
    for number, edge in sorted(edges.items()):
        children[edge["parent_pdef"]].append(number)
        child_ids.add(edge["child_pdef"])

    def walk(definition, path):
        if definition not in children:
            yield definition, path
        for number in children.get(definition, ()):
            yield from walk(edges[number]["child_pdef"], (*path, number))

    for root in children:
        if root not in child_ids:
            yield from walk(root, ())


def _declared_solid_count(entities, row):
    """Inventory direct, unique solid members of a leaf shape representation."""
    refs = row["representation_ids"]
    if len(refs) != 1:
        return None
    shapes = list(xc._iter_step_subentities(entities[refs[0]]))
    if len(shapes) != 1:
        return None
    kind, fields = shapes[0]
    if kind not in {"SHAPE_REPRESENTATION", "ADVANCED_BREP_SHAPE_REPRESENTATION",
                    "FACETED_BREP_SHAPE_REPRESENTATION"} or len(fields) != 3:
        return None
    token = fields[1].strip()
    if not token.startswith("(") or not token.endswith(")"):
        return None
    items = [xc._parse_step_ref_arg(a) for a in xc._split_step_entity_args(token[1:-1])]
    if len(items) != len(set(items)) or any(item not in entities for item in items):
        return None
    solids = 0
    for item in items:
        sub = list(xc._iter_step_subentities(entities[item]))
        if len(sub) != 1:
            return None
        name, args = sub[0]
        if name in {"MANIFOLD_SOLID_BREP", "FACETED_BREP"} and _ref(args, 1) in entities:
            solids += 1
        elif name not in {"AXIS2_PLACEMENT_3D", "GEOMETRIC_CURVE_SET"}:
            return None
    return solids


def _instance_inventory(entities, rows, occurrences, transferred):
    """Check every leaf, even when the kernel claims only single-region parts."""
    if any(type(item.get("solid_count")) is not int or item["solid_count"] <= 0
           or not _rigid_placement(item.get("world_transform_4x4")) for item in transferred):
        return None
    expected = {}
    for row in rows.values():
        count = _declared_solid_count(entities, row)
        if not count or not row["part_name"]:
            return None
        expected[row["definition_id"]] = (row["part_name"], count)

    def key(item, name, count):
        return (item["instance_name"], name, count, tuple(np.round(np.asarray(item["world_transform_4x4"]).ravel(), 5)))

    left = Counter(key(item, *expected[item["definition_id"]]) for item in occurrences)
    right = Counter(key(item, item["part_name"], item.get("solid_count")) for item in transferred)
    if left != right or not all(k[0] for k in left):
        return None
    for row in rows.values():
        row["solids_per_instance"] = expected[row["definition_id"]][1]
    return sum(expected[item["definition_id"]][1] for item in occurrences)


def inspect_projected_assembly(path: Path) -> dict | None:
    """Return a BOM only for declared assembly usage, never for a bag of named solids."""
    path = Path(path)
    if path.suffix.lower() not in {".stp", ".step"}:
        return None
    raw = path.read_bytes()
    if b"USAGE_OCCURRENCE" not in raw.upper():
        return None
    entities = xc._parse_step_entities_map(raw.decode("utf-8", errors="replace"))
    edges, relationships, shapes = {}, defaultdict(list), defaultdict(list)
    warnings = []
    for number, rhs in entities.items():
        upper = rhs.upper()
        if "USAGE_OCCURRENCE" in upper:
            subs = xc._iter_step_subentities(rhs)
            edge = xc._extract_nauo_from_subentities(subs)
            if edge:
                edges[number] = edge
            elif any(kind in xc._NAUO_ENTITY_NAMES for kind, _ in subs):
                warnings.append(f"装配实例 #{number} 的父件或子件引用缺失。")
        if "SHAPE_DEFINITION_REPRESENTATION" in upper or "CONTEXT_DEPENDENT_SHAPE_REPRESENTATION" in upper:
            for kind, args in xc._iter_step_subentities(rhs):
                if kind == "CONTEXT_DEPENDENT_SHAPE_REPRESENTATION":
                    pds = _args(entities, _ref(args, 1), "PRODUCT_DEFINITION_SHAPE")
                    relationships[_ref(pds, 2)].append(_ref(args, 0))
                elif kind == "SHAPE_DEFINITION_REPRESENTATION":
                    pds = _args(entities, _ref(args, 0), "PRODUCT_DEFINITION_SHAPE")
                    rep = _ref(args, 1)
                    if rep in entities:
                        shapes[_ref(pds, 2)].append(rep)
    if not edges and not warnings:
        return None
    incomplete = bool(warnings)
    placements = {
        number for number, records in relationships.items()
        if number in edges and len(records) == 1 and _placement_record(entities, records[0], edges[number], shapes)
    }
    # XCAF may rename occurrences or combine different products by label. Use
    # its geometry independently, and retain STEP definition IDs for grouping.
    # Never transfer unresolved placement records to the native kernel.
    # The Python tree still preserves the BOM and flags the affected paths.
    if incomplete or len(placements) != len(edges):
        reader = xc._read_step_pure_python_fallback(path, ents=entities)
    else:
        reader = xc.read_step_xcaf_assembly(path)
    tree = reader if reader["engine"] == "pure_python_fallback" else xc._read_step_pure_python_fallback(path, ents=entities)
    materials = xc._extract_step_styling_and_materials(entities)["material_by_pdef"]
    rows, occurrences = {}, []
    for (definition, edge_path), occurrence in zip(
        _definition_paths(edges), tree["occurrences"] if edges else (), strict=True
    ):
        if definition not in rows:
            part_number, part_name = _product(entities, definition)
            material = materials.get(definition)
            rows[definition] = {
                "item_no": len(rows) + 1, "definition_id": f"#{definition}",
                "part_number": part_number, "part_name": part_name,
                "material": material, "material_status": "declared" if material else "unknown",
                "quantity": 0, "instance_names": [], "representation_ids": shapes.get(definition, []),
            }
            if definition not in entities or not shapes.get(definition):
                incomplete = True
                warnings.append(f"零件定义 #{definition} 缺少实体或几何表示，不能确认其完整性。")
            if not part_number:
                warnings.append(f"零件定义 #{definition} 未提供产品编号。")
        row = rows[definition]
        edge = edges[edge_path[-1]]
        name = edge["name"] or edge["id"] or None
        row["quantity"] += 1
        row["instance_names"].append(name)
        known = all(n in placements for n in edge_path)
        matrix = occurrence["world_transform_4x4"]
        known = known and _rigid_placement(matrix)
        occurrences.append({
            "item_no": row["item_no"], "definition_id": row["definition_id"],
            "instance_name": name, "path": occurrence["path"],
            "occurrence_path": [f"#{n}" for n in edge_path],
            "transform_status": "declared" if known else "unknown",
            "world_transform_4x4": matrix if known else None,
        })
    if any(item["world_transform_4x4"] is None for item in occurrences):
        warnings.append("部分装配实例的世界变换缺少依据，未假定它们位于原点。")
    expanded = None
    if reader["total_leaf_instances"] != len(occurrences):
        warnings.append("XCAF 读取的零件实例数与 STEP 装配关系不一致。")
        incomplete = True
    elif reader is not tree:
        # OCP labels and enumeration order can differ. Compare placements as a
        # multiset so duplicated occurrences cannot disappear in this check.
        def transforms(items):
            return Counter(tuple(np.round(np.asarray(o["world_transform_4x4"]).ravel(), 5)) for o in items)

        if transforms(reader["occurrences"]) != transforms(tree["occurrences"]):
            warnings.append("XCAF 与 STEP 关系树的世界变换不一致，无法确认装配位置。")
            incomplete = True
        elif not incomplete and all(o["world_transform_4x4"] is not None for o in occurrences):
            expanded = _instance_inventory(entities, rows, occurrences, reader["occurrences"])
            if not expanded:
                warnings.append("STEP 与 XCAF 无法逐实例核对零件名称、放置位置和实体数量。")
                incomplete = True
    if any(count > 1 for count in Counter(r["part_name"] for r in rows.values()).values()):
        warnings.append("存在同名的不同零件定义，已按 PRODUCT_DEFINITION 分列。")
    return {
        "schema": "cad-projected-assembly/v1", "engine": reader["engine"],
        "structure_complete": not incomplete,
        "status": "partial" if warnings else "passed", "geometry_status": "not_checked",
        "source_step_path": str(path), "source_sha256": hashlib.sha256(raw).hexdigest(),
        "root_name": tree["root_name"], "root_names": tree["root_names"],
        **({"verified_instance_solid_count": expanded} if expanded else {}),
        "unique_part_count": len(rows), "total_leaf_instances": len(occurrences),
        "bom_rows": list(rows.values()), "occurrences": occurrences, "warnings": warnings,
    }


def _local_facets(path: Path, report: dict):
    """Read geometry once in definition space; the mesh reader's placement hints are not parent paths."""
    entities = xc._parse_step_entities_map(path.read_text(encoding="utf-8", errors="replace"))
    by_definition = {}
    for row in report["bom_rows"]:
        solids = []
        for rep in row["representation_ids"]:
            fields = _args(entities, rep, "FACETED_BREP_SHAPE_REPRESENTATION")
            if len(fields) < 2:
                raise ValueError("STEP assembly requires OpenCASCADE for non-faceted geometry")
            for item in xc._parse_step_ref_list_arg(fields[1]):
                if _args(entities, item, "AXIS2_PLACEMENT_3D"):
                    continue
                args = _args(entities, item, "FACETED_BREP")
                if not args or not _ref(args, 1):
                    raise ValueError("Unsupported component geometry in faceted STEP assembly")
                entities[item] = f"FACETED_BREP('solid_{item}',{args[1]})"
                solids.append(f"solid_{item}")
        if not solids:
            raise ValueError(f"Missing component geometry for {row['definition_id']}")
        by_definition[row["definition_id"]] = solids
    with TemporaryDirectory(prefix="assembly-") as directory:
        local = Path(directory) / "definitions.step"
        with local.open("w", encoding="utf-8") as stream:
            stream.write("ISO-10303-21;\nDATA;\n")
            for number, rhs in entities.items():
                if "REPRESENTATION_RELATIONSHIP_WITH_TRANSFORMATION" not in rhs.upper() and "MAPPED_ITEM" not in rhs.upper():
                    stream.write(f"#{number}={rhs};\n")
            stream.write("ENDSEC;\nEND-ISO-10303-21;\n")
        parts = read_assembly_step_parts(local)
    for occ in report["occurrences"]:
        for key in by_definition[occ["definition_id"]]:
            if key not in parts:
                raise ValueError(f"Missing STEP assembly geometry for {key}")
            yield _apply_world_matrix_to_tris(parts[key][0], np.asarray(occ["world_transform_4x4"]))[0]


def load_projected_assembly_mesh(path: Path, report: dict) -> SolidMesh3D:
    from .hlr_projector import _weld_triangles_to_mesh
    from cad_skill_core.revision.common import sha256_file

    report["geometry_status"] = "failed"
    if sha256_file(path) != report["source_sha256"]:
        raise ValueError("STEP assembly changed after inspection")
    if not report["structure_complete"]:
        raise ValueError("STEP assembly geometry or component references are incomplete or inconsistent")
    if not report["occurrences"] or any(not _rigid_placement(o["world_transform_4x4"]) for o in report["occurrences"]):
        raise ValueError("Cannot project STEP assembly without reliable instance transforms")
    parts = _tessellate_step_parts_via_ocp(path)
    if parts:
        if len(parts) != report.get("verified_instance_solid_count", report["total_leaf_instances"]):
            raise ValueError("STEP solid and instance counts differ; component coverage is unverified")
        triangles = [tris for tris, _ in parts.values()]
        engine = "ocp_step"
    else:
        triangles = list(_local_facets(path, report))
        engine = "faceted_world_transforms"
    mesh = _weld_triangles_to_mesh(np.vstack(triangles))
    if sha256_file(path) != report["source_sha256"]:
        raise ValueError("STEP assembly changed during projection")
    report.update(geometry_status="loaded", geometry_engine=engine, solid_count=len(triangles))
    return mesh


def _cell(text):
    value = str(text or "")
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value


def publish_projected_assembly(report: dict, output_dir: Path) -> dict[str, str]:
    from cad_skill_core.cad_drivers.native_ops import _publish_output_safe
    from ._projection_output import _output_directory

    dest = _output_directory(Path(output_dir))
    with TemporaryDirectory(prefix=".bom-", dir=dest) as directory:
        csv_path, json_path = (Path(directory) / f"assembly_bom.{ext}" for ext in ("csv", "json"))
        json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
        with csv_path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["序号", "STEP 定义", "件号", "名称", "材料", "数量", "实例名称"])
            for row in report["bom_rows"]:
                writer.writerow([row["item_no"], row["definition_id"], _cell(row["part_number"]),
                                 _cell(row["part_name"]), _cell(row["material"]), row["quantity"],
                                 _cell("、".join(name or "" for name in row["instance_names"]))])
        return {
            "bom_csv_path": str(_publish_output_safe(csv_path, dest / csv_path.name)),
            "bom_json_path": str(_publish_output_safe(json_path, dest / json_path.name)),
        }
