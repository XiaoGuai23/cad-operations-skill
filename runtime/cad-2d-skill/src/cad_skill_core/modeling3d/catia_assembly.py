"""Offline CATProduct reference matching and checked, flat STEP assembly export.

Only explicit inputs are read. A product dictionary, a document ID and a
transformation each establish different facts. None alone proves an assembly.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from contextlib import ExitStack
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import numpy as np

from cad_skill_core.revision.common import sha256_file

from .catia_input import _MAX_PART_BYTES, _validate_part, resolve_catia_source
from .catia_product import _part_document_id, _product_strings, inspect_catia_product
from .catia_stl import UnpairedSTLEdges


def _component(path: Path, *, display=None) -> dict[str, Any]:
    if path.suffix.lower() != ".catpart":
        raise ValueError("Only individual .CATPart files are accepted as components")
    _validate_part(path)
    with path.open("rb") as stream:
        data = stream.read(_MAX_PART_BYTES + 1)
    if not data or len(data) > _MAX_PART_BYTES or len(data) != path.stat().st_size:
        raise ValueError("CATPart changed during reference matching")
    try:
        name = _product_strings(data)[1][0]
    except ValueError:
        name = None
    part = {
        "file": path.name, "part_name": name, "source_sha256": hashlib.sha256(data).hexdigest(),
        "document_id": _part_document_id(data),
    }
    if display is not None:
        display.observe(part, data)
    return part


def _explicit_files(paths: Sequence[Path | str]) -> list[Path]:
    if isinstance(paths, (str, bytes)) or len(paths) > 256:
        raise ValueError("Supply at most 256 explicit files per input list")
    return [Path(value).expanduser().resolve(strict=True) for value in paths]


def _match_documents(report: dict, paths: list[Path], *, display=None) -> dict[str, Any]:
    parts = []
    by_id = {}
    for index, path in enumerate(paths):
        part = _component(path, display=display)
        key = part["document_id"]
        if key:
            if key in by_id:
                raise ValueError("多个 CATPart 共用同一文档标识，请只提供一个明确版本。")
            by_id[key] = index
        parts.append(part)
    used: Counter[int] = Counter()
    unresolved, conflicts = [], []
    for item in report["instances"]:
        index = by_id.get(item["reference_document_id"])
        item["component_index"] = index
        if index is None:
            unresolved.append(item["name"])
            continue
        used[index] += 1
        part = parts[index]
        if part["part_name"] != item["reference_name_candidate"] or not part["part_name"]:
            conflicts.append(item["name"])
    for index, part in enumerate(parts):
        part["instance_count"] = used[index]
    unused = [part["file"] for part in parts if not part["instance_count"]]
    complete = bool(used and not unresolved and not conflicts and not unused)
    return {
        "status": "document_ids_match" if complete else "incomplete",
        "components": parts, "matched_document_count": len(used),
        "matched_instance_count": sum(used.values()), "unmatched_instances": unresolved,
        "name_conflicts": conflicts, "unused_files": unused, "revision_verified": False,
    }


def inspect_catia_assembly(
    path: Path | str, *, component_paths: Sequence[Path | str] = (),
    assembly_stl_mm_path: Path | str | None = None, part_stl_mm_paths: Sequence[Path | str] = (),
) -> dict[str, Any]:
    """Verify supplied IDs, optionally comparing placements with explicit millimetre STL exports."""
    if (assembly_stl_mm_path is not None) != bool(part_stl_mm_paths):
        raise ValueError("装配位置核对需要同时提供总装 STL 和每种零件的 STL，并确认单位为毫米。")
    source = Path(path).expanduser().resolve(strict=True)
    report = inspect_catia_product(source)
    display = None
    if component_paths:
        if assembly_stl_mm_path is not None:
            from .catia_identity_display import IdentityDisplay

            display = IdentityDisplay.for_product(report)
        check = _match_documents(report, _explicit_files(component_paths), display=display)
        report["component_check"] = check
        report["resolved_reference_count"] = check["matched_document_count"]
        report["limitations"].append("Only explicitly supplied CATPart files were compared. Design revisions remain unverified.")
    if assembly_stl_mm_path is not None:
        from .catia_placement import crosscheck_catia_placements

        links = report.get("component_check", {})
        labels = None
        if links.get("status") == "document_ids_match":
            labels = {part["document_id"]: Path(part["file"]).stem for part in links["components"]}
        assembly_stl = Path(assembly_stl_mm_path).expanduser().resolve(strict=True)
        part_stls = _explicit_files(part_stl_mm_paths)
        try:
            check = crosscheck_catia_placements(
                source, assembly_stl, part_stls, units="mm", document_labels=labels,
                _identity_display=display if labels else None,
            )
        except ValueError as exc:
            # Preserve independently established document links when the
            # external evidence is unusable. Never place a partial assembly.
            if sha256_file(source) != report["source_sha256"]:
                raise ValueError("CATProduct changed during placement verification") from exc
            report["placement_check"] = {"status": "failed", "reason": str(exc), "assembly_ready": False}
            report["corroborated_position_count"] = 0
            if isinstance(exc, UnpairedSTLEdges) and links.get("status") == "document_ids_match":
                report["placement_check"].update(requires_native_trim_check=True, native_trim_check_attempted=False)
                report["warnings"] = [
                    "STL 存在未配对的边，预检未能确认位置。可用 convert-step 核对原生裁剪边，"
                    "只有同一条边的分段差异得到验证且位置全部一致时才能导出。"
                ]
            else:
                report["warnings"] = [f"装配位置核对失败，不能生成装配 STEP。{exc}"]
            return report
        if check["sources"]["product"]["sha256"] != report["source_sha256"]:
            raise ValueError("CATProduct changed during placement verification")
        report["placement_check"] = check
        report["corroborated_position_count"] = check["native_link_match_count"]
    return report


def _verify_aliases(links: dict, poses: dict) -> None:
    """Filename evidence alone cannot authorize a label mismatch."""
    for alias in poses.get("label_aliases", []):
        name, document = alias["reference_name"], alias["reference_document_id"]
        label = alias["stl_label"]
        component, = [c for c in links["components"] if c["document_id"] == document]
        source = component.get("source_import", {})
        stl = component.get("stl_check", {})
        shell = stl.get("shell_check", {})
        mesh = poses["sources"]["part_stls"][name]
        occurrences = [p for p in poses["placements"] if p["reference_name"] == name]
        if (component["part_name"] != name or Path(component["file"]).stem != label
                or Path(mesh["path"]).stem != label or name == label
                or source.get("native_geometry_read") is not True
                or source.get("source_sha256") != component["source_sha256"]
                or source.get("geometry", {}).get("self_intersection_check") != "passed"
                or stl.get("stl_sha256") != mesh["sha256"]
                or stl.get("surface_check", {}).get("status") != "sampled_match"
                or type(shell.get("native_shell_count")) is not int or shell["native_shell_count"] < 1
                or type(shell.get("mesh_shell_count")) is not int
                or shell["native_shell_count"] != shell["mesh_shell_count"]
                or not occurrences or len(occurrences) != component["instance_count"]
                or any(p["reference_document_id"] != document or p["evidence"] != "native_prdbagrep_and_stl"
                       for p in occurrences)):
            raise ValueError("零件 STL 标签与原生名称不同，尚未完成文档、实体和原生位置核对。")


def _checked_occurrences(report: dict) -> list[dict]:
    """Only document-bound, independently corroborated placements may be exported."""
    from .catia_placement import _TOLERANCE_MM

    links = report.get("component_check") or {}
    poses = report.get("placement_check") or {}
    count = report["instance_count"]
    if (not count or links.get("status") != "document_ids_match"
            or links["matched_instance_count"] != count or links["matched_document_count"] != report["reference_count"]
            or report["name_record_pair_count"] != count):
        raise ValueError("CATProduct 缺少完整的 CATPart 标识或名称对应，未生成装配 STEP。")
    if poses.get("status") == "failed":
        raise ValueError(f"装配位置核对失败。{poses['reason']}")
    if poses.get("label_aliases"):
        _verify_aliases(links, poses)
    if (not poses or poses["unresolved_instance_count"] or poses["native_conflict_count"]
            or poses["unmatched_native_offsets"] or len(poses["placements"]) != count):
        raise ValueError("装配位置证据不完整或有冲突，未生成装配 STEP。")
    if poses.get("tolerance_mm") != _TOLERANCE_MM:
        raise ValueError("装配位置核对阈值不一致。")
    by_name = {item["name"]: item for item in report["instances"]}
    if len(by_name) != count:
        raise ValueError("CATProduct contains repeated instance labels or unsupported nested paths")
    rows = []
    for pose in poses["placements"]:
        name = pose["instance_name"]
        item = by_name.pop(name, None)
        if (not item or pose.get("conflict") or item["reference_name_candidate"] != pose["reference_name"]
                or item["reference_document_id"] != pose["reference_document_id"]):
            raise ValueError("CATProduct component identity differs from placement evidence")
        if "local_trim_check" in pose and pose["evidence"] != "native_prdbagrep_and_stl":
            raise ValueError("分段接缝需要独立的原生位置记录。")
        placement = pose.get("native_max_error_mm" if pose["evidence"] == "native_prdbagrep_and_stl"
                             else "identity_error_mm")
        if any(type(v) not in (int, float) or not 0 <= v <= _TOLERANCE_MM
               for v in (pose.get("max_error_mm"), placement)):
            raise ValueError("装配位置残差缺失或超过核对阈值。")
        if (item["link_status"] == "position_record" and pose["evidence"] == "native_prdbagrep_and_stl"
                and item["position_offset"] == pose["native_offset"] and item["position_offset"] is not None):
            matrix = pose["native_world_transform_4x4"]
        elif item["link_status"] == "no_position_attribute" and pose["evidence"] == "stl_identity_only":
            # Independent point-by-point proof is mandatory. Absent properties
            # alone are never interpreted as identity or a fixed component.
            matrix = np.eye(4).tolist()
        else:
            raise ValueError(f"组件 {name} 的位置未经独立确认。")
        rows.append({
            "instance_name": name, "reference_name": pose["reference_name"],
            "reference_document_id": item["reference_document_id"], "world_transform_4x4": matrix,
            "evidence": pose["evidence"], "position_offset": item["position_offset"],
            "max_fit_error_mm": pose["max_error_mm"],
            "max_placement_error_mm": placement,
        })
        if "local_trim_check" in pose:
            rows[-1]["assembly_trim_check"] = pose["assembly_trim_check"]
            rows[-1]["native_placed_trim_check"] = pose["native_placed_trim_check"]
        if pose["evidence"] == "stl_identity_only" and "display_mesh_check" in pose:
            rows[-1]["display_mesh_check"] = pose["display_mesh_check"]
    return rows


def _check_part_mesh(info: dict, evidence: dict, *, step: Path | None = None) -> dict:
    """Screen for wrong revisions before using local STL as placement evidence."""
    from .catia_stl import read_catia_stl_segments

    path = Path(evidence["path"])
    if sha256_file(path) != evidence["sha256"]:
        raise ValueError("Component STL changed after placement verification")
    [(_, triangles)] = read_catia_stl_segments(path)
    if sha256_file(path) != evidence["sha256"]:
        raise ValueError("Component STL changed during geometry verification")
    pts = triangles.reshape(-1, 3)
    bounds = np.concatenate((pts.min(axis=0), pts.max(axis=0)))
    a, b, c = (triangles - pts.mean(axis=0)).transpose(1, 0, 2)
    volume = float(np.einsum("ij,ij->", a, np.cross(b, c)) / 6.0)
    geometry = info["geometry"]
    diff = float(np.max(np.abs(bounds - np.asarray(geometry["bbox_mm"]))))
    relative = abs(volume / geometry["volume_mm3"] - 1.0)
    # STL is chordal. These are gross mismatch screens, not part tolerances.
    prism = None
    if diff <= 0.1 and relative > 0.005 and step is not None:
        from .catia_cylinder_mesh import check_round_mesh

        prism = check_round_mesh(step, triangles, geometry, volume)
    if not (diff <= 0.1 and (relative <= 0.005 or prism and prism["corrected_volume_relative"] <= 0.005)):
        raise ValueError(f"CATPart 与零件 STL 的外形或体积不一致。边界差 {diff:.6g} mm，体积相对差 {relative:.6g}。")
    result = {"stl_sha256": evidence["sha256"], "bbox_delta_mm": diff, "volume_relative": relative}
    if prism:
        result["chord_volume_check"] = prism
    if step is not None:
        from .catia_stl import check_mesh_shells
        from .catia_surface import check_surface_samples

        result["shell_check"] = check_mesh_shells(step, triangles)
        result["surface_check"] = check_surface_samples(step, triangles)
    return result


def _verify_assembly_sources(product: Path, paths: list[Path], report: dict) -> None:
    """All snapshots must still describe the files selected for this export."""
    if sha256_file(product) != report["source_sha256"]:
        raise ValueError("CATProduct changed during export")
    for path, item in zip(paths, report["component_check"]["components"], strict=True):
        if sha256_file(path) != item["source_sha256"]:
            raise ValueError("CATPart changed during assembly export")
    sources = report["placement_check"]["sources"]
    for source in (sources["assembly_stl"], *sources["part_stls"].values()):
        if sha256_file(Path(source["path"])) != source["sha256"]:
            raise ValueError("STL changed during assembly export")


def convert_catia_assembly_to_step(
    path: Path | str, output_dir: Path | str, *, component_paths: Sequence[Path | str],
    assembly_stl_mm_path: Path | str, part_stl_mm_paths: Sequence[Path | str],
) -> dict[str, Any]:
    """Export a review STEP only if every part decodes and every occurrence is accounted for."""
    from cad_skill_core.cad_drivers.native_ops import _publish_output_safe
    from ._projection_output import _output_directory
    from .catia_step_writer import write_verified_step_assembly

    paths = _explicit_files(component_paths)
    report = inspect_catia_assembly(
        path, component_paths=paths, assembly_stl_mm_path=assembly_stl_mm_path, part_stl_mm_paths=part_stl_mm_paths,
    )
    links = report.get("component_check") or {}
    if links.get("status") != "document_ids_match":
        raise ValueError("CATProduct 缺少完整的 CATPart 标识或名称对应，未生成装配 STEP。")
    if not report.get("placement_check"):
        raise ValueError("装配转换需要完整的总装与零件 STL。")
    output = _output_directory(Path(output_dir))
    components = links["components"]
    with TemporaryDirectory(prefix=".cad-assembly-", dir=output) as folder, ExitStack() as stack:
        stage = Path(folder)
        part_steps = {}
        by_name = {item["part_name"]: (src, item) for src, item in zip(paths, components, strict=True)}
        if len(by_name) != len(components):
            raise ValueError("CATPart native names must be unique within an assembly")

        def load(name):
            src, item = by_name[name]
            document = item["document_id"]
            if document in part_steps:
                return part_steps[document]
            try:
                step, info = stack.enter_context(resolve_catia_source(src, stage_parent=stage))
            except ValueError as exc:
                raise ValueError(f"无法转换装配零件 {src.name}。{exc}") from exc
            if info["source_sha256"] != item["source_sha256"]:
                raise ValueError("CATPart changed after document matching")
            if (info.get("solid_only") is False or info.get("geometry_scope") == "solid_and_planar_fills"
                    or info.get("geometry", {}).get("sheet_count")):
                raise ValueError(f"装配零件 {src.name} 含独立片面，无法作为纯实体装配。")
            item["source_import"] = info
            part_steps[document] = step
            return step

        poses = report["placement_check"]
        if poses.get("requires_native_trim_check"):
            from .catia_placement import crosscheck_catia_placements

            poses = crosscheck_catia_placements(
                Path(path).expanduser().resolve(strict=True), Path(assembly_stl_mm_path).expanduser().resolve(strict=True),
                _explicit_files(part_stl_mm_paths), units="mm", _native_step_for=load,
                document_labels={item["document_id"]: Path(item["file"]).stem for item in components},
            )
            if poses["sources"]["product"]["sha256"] != report["source_sha256"]:
                raise ValueError("CATProduct changed during native trim verification")
            report["placement_check"] = poses

        def verify(name):
            item = by_name[name][1]
            if "stl_check" not in item:
                step = load(name)
                mesh = poses["sources"]["part_stls"][name]
                try:
                    item["stl_check"] = _check_part_mesh(item["source_import"], mesh, step=step)
                except ValueError as exc:
                    raise ValueError(f"装配零件 {item['file']} 的 STL 核对失败。{exc}") from exc

        for alias in poses.get("label_aliases", []):
            verify(alias["reference_name"])
        occurrences = _checked_occurrences(report)
        for name in by_name:
            verify(name)
        staged = stage / "assembly.step"
        readback = write_verified_step_assembly(
            staged, root_name=report["assembly_name"], part_steps=part_steps, occurrences=occurrences,
        )
        readback.pop("output", None)
        if (readback.get("status") != "passed" or readback["occurrence_count"] != report["instance_count"]
                or readback["reference_count"] != len(paths)):
            raise ValueError("STEP assembly readback did not confirm all components")
        _verify_assembly_sources(Path(path).expanduser(), paths, report)
        digest = sha256_file(staged)
        saved = _publish_output_safe(staged, output / "assembly.step", expected_sha256=digest)
    warnings = ["原生零件几何与装配位置已离线核对。装配约束、版本、设计历史、PMI 及真实 CATIA 验收待复核。"]
    pending_fills = [item["file"] for item in components if item["source_import"].get("unresolved_native_fills")]
    if pending_fills:
        warnings.append(f"装配仅含实体。{len(pending_fills)} 个零件的独立 Fill 片面未核实，详见转换记录。")
    if poses.get("label_aliases"):
        warnings.append("部分 STL 标签使用了文件名。已核对文档标识、零件几何和原生位置，装配保留原生零件名称。")
    if any("assembly_trim_check" in pose for pose in occurrences):
        warnings.append("部分 STL 的相邻面分别采样同一椭圆交线，已对照原生边界核查。网格坐标保持原值。")
    if any("chord_volume_check" in item["stl_check"] for item in components):
        warnings.append("部分圆柱零件的 STL 为内接棱柱。已核对每层顶点、侧面和端盖，并分别记录原始体积差及弦差校正结果。")
    if any(item["source_import"].get("conversion", {}).get("repairs") for item in components):
        warnings.append("部分原生零件经过曲面或拓扑恢复，修复明细见各零件转换记录。")
        for item in components:
            for repair in item["source_import"].get("conversion", {}).get("repairs", []):
                if repair.get("trim_warning"):
                    warnings.append(f"{item['file']} 的裁剪记录需复核。{repair['trim_warning']}")
    if poses["identity_only_count"]:
        warnings.append(f"{poses['identity_only_count']} 个实例缺少原生位置属性，单位变换由配套 STL 逐点核对。")
    return {
        "schema": "cad-catia-assembly-conversion/v1", "status": "partial", "warnings": warnings,
        "output_step_path": str(saved), "source_import": {
            "format": "catproduct", "method": "native_components_checked_placements", "review_required": True,
            "native_geometry_read": True, "source_sha256": report["source_sha256"], "step_sha256": digest,
            "assembly_stl_sha256": poses["sources"]["assembly_stl"]["sha256"],
            "components": components, "occurrences": occurrences,
            **({"unresolved_fill_components": pending_fills, "geometry_equivalence_verified": False}
               if pending_fills else {}),
            "verified_stl_aliases": poses.get("label_aliases", []),
            "native_position_count": poses["native_link_match_count"], "stl_identity_count": poses["identity_only_count"],
            "readback": readback, "warnings": warnings,
        },
    }
