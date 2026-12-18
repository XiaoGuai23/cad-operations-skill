"""Separate a verified native CATPart solid and its planar faces for review.

The mixed export is kept intact. Only a second, independently checked solid
can enter HLR. The ZIP publishes the three artifacts and their review record together.
"""

from __future__ import annotations

from hashlib import sha256
import json
import math
from pathlib import Path
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile

from cad_skill_core.revision.common import sha256_file
from .catia_input import _solid_evidence, resolve_catia_source
from .hlr_projector import project_external_3d_file_to_2d


def _same_file(path: Path, expected: str) -> None:
    if (path.is_symlink() or not path.is_file() or not path.stat().st_size
            or path.resolve(strict=True) != path or sha256_file(path) != expected):
        raise ValueError(f"审图文件缺失或内容发生变化。{path.name}")


def _verify_pair(mixed: Path, solid: Path, info: dict) -> dict:
    geo = info["geometry"]
    inventory = info["conversion"]["native_fill_inventory"]
    repair = info["conversion"]["repairs"][-1]
    count = geo["sheet_count"]
    if not (
        info["geometry_scope"] == "solid_and_planar_fills" and info["native_geometry_read"] is True
        and info["solid_only"] is False and info["review_required"] is True
        and geo["solid_count"] == 1 and geo["mass_properties_scope"] == "solid_only"
        and len(geo["sheets"]) == count == geo["sheet_face_count"] and count > 0
        and geo["solid_face_count"] + count == geo["face_count"] == info["conversion"]["reported_face_count"]
        and repair["solid_readback"] == "passed" and not inventory["unresolved_feature_offsets"]
        and all(s["self_intersection_check"] == "passed" and s["type"] == "plane" for s in geo["sheets"])
        and ((inventory["status"] == "retained" and repair.get("retained_sheet_count") == count)
             or (inventory["status"] == "reconstructed_for_review" and repair.get("restored_sheet_count") == count))
    ):
        raise ValueError("仅支持一件已独立核实的实体和完整可追溯的平面片。")
    _same_file(mixed, info["step_sha256"])
    _same_file(solid, repair["solid_step_sha256"])
    evidence = _solid_evidence(solid, {
        "reported_body_count": 1, "reported_face_count": geo["solid_face_count"],
        "expected_region_topology": [geo["solid_region_topology"]],
    })
    # The same STEP was read twice, so the two sets of solid metrics must
    # agree independently of the surface count in the mixed document.
    if any(evidence[k] != geo[k] for k in ("centroid_mm", "bbox_mm", "volume_mm3", "surface_mm2")):
        raise ValueError("独立实体与混合件的实体部分测量不符。")
    return evidence


def _printable(doc, entity) -> bool:
    layer = doc.layers.get(entity.dxf.layer)
    return not (layer.is_off() or layer.is_frozen() or entity.dxf.get("invisible", 0)) and bool(layer.dxf.get("plot", 1))


def _check_audited_dxf(sheet: dict, stage: Path, length: int, digest: str) -> None:
    audit_path = Path(sheet["audit_path"])
    if (audit_path.parent.parent.parent != stage or audit_path.name != "audit.json"
            or audit_path.resolve(strict=True) != audit_path):
        raise ValueError("无法核实本次实体审图的出图记录。")
    audit = json.loads(audit_path.read_bytes())
    outputs = [a for a in audit["artifacts"] if a.get("type") == "dxf"]
    if (audit["status"] != "partial" or audit["summary"]["errors"] != 0 or len(outputs) != 1
            or outputs[0]["path"] != "output/drawing.dxf" or outputs[0]["size"] != length
            or outputs[0]["sha256"] != digest):
        raise ValueError("实体三视图与通过出图检查的 DXF 不符。")


def _verify_sheet(sheet: dict, stage: Path, solid_sha: str, count: int, bounds: list) -> tuple[Path, str]:
    import ezdxf
    from cad_skill_core.layout.plan import _parse_scale
    from cad_skill_core.standards.profile import load_standard
    from cad_skill_core.web_assets import resolve_knowledge_dir

    if sheet.get("status") != "partial" or not sheet.get("dxf_path"):
        raise ValueError("实体三视图未能完整出图，请检查字体、图幅、比例和出图环境。")
    meta = sheet["dimension_metadata"]
    envelope = meta["envelope"]
    target = Path(sheet["dxf_path"])
    if not (
        target.parent == stage and target.suffix.lower() == ".dxf" and not target.is_symlink()
        and target.resolve(strict=True) == target
        and sheet["source_import"]["source_sha256"] == solid_sha
        and sheet["views"] == ["front", "top", "left"] and sheet["section_mode"] == "none"
        and meta["status"] == "solid_envelope_only" and meta["dimension_count"] == 3
        and envelope["step_bounds_status"] == "corroborated"
        and envelope.get("reprojection", {}).get("status", "corroborated") == "corroborated"
        and len(bounds) == len(envelope["step_bounds_mm"]) == 6
        and math.dist(bounds, envelope["step_bounds_mm"]) <= 1e-6
    ):
        raise ValueError("实体外形尺寸或三视图依据不完整。")
    checked_hash = sha256_file(target)
    _check_audited_dxf(sheet, stage, target.stat().st_size, checked_hash)
    standard = load_standard(resolve_knowledge_dir() / "standards" / "gb-mechanical.yaml")
    paper = standard.sheets[sheet["sheet_size"]]
    multiplier = 1.0 / float(_parse_scale(sheet["scale"]))
    doc = ezdxf.readfile(target)
    model = doc.modelspace()
    texts = list(model.query("TEXT"))
    labels = [e.dxf.text for e in texts]
    warning = f"仅画实体，另存{count}张独立平面片。仅供审图，禁止用于加工。"
    dims = list(model.query("DIMENSION"))
    audit = doc.audit()
    if not (
        not audit.errors and not audit.fixes
        and all(labels.count(t) == 1 for t in ("主视图", "俯视图", "左视图", warning))
        and all(t.dxf.layer == "TEXT" and _printable(doc, t) and t.dxf.height >= 2
                and 0 < t.dxf.insert.x < paper.width_mm and 0 < t.dxf.insert.y < paper.height_mm for t in texts)
        and len(dims) == 3 and all(d.dimtype == 0 and d.dxf.layer == "DIM" and _printable(doc, d) for d in dims)
    ):
        raise ValueError("实体审图 DXF 未保留完整的视图、原生尺寸和排除说明。")
    # HLR emits front width, front height, then left depth.
    for d, axis in zip(dims, (0, 2, 1)):
        factor = d.override().get("dimlfac", 1.0)
        value = d.get_measurement() * factor
        span = bounds[axis + 3] - bounds[axis]
        expected = f"{span:.2f}".rstrip("0").rstrip(".")
        shown = [t for t in d.virtual_entities() if t.dxftype() in {"TEXT", "MTEXT"}]
        if (not math.isclose(value, span, rel_tol=0.0, abs_tol=0.005) or round(value, 2) != round(span, 2)
                or d.dxf.get("angle", 0.0) != (90.0 if axis == 2 else 0.0)
                or not math.isclose(factor, multiplier, rel_tol=1e-9, abs_tol=0.0)
                or d.dxf.text not in ("<>", expected) or len(shown) != 1
                or shown[0].dxf.text != expected or not _printable(doc, shown[0])):
            raise ValueError("实体审图尺寸与 STEP 轮廓不匹配。")
    _same_file(target, checked_hash)
    return target, checked_hash


def _archive(path: Path, files: dict[str, Path], report: dict) -> str:
    index = report["files"]
    content = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
    with ZipFile(path, "x", compression=ZIP_DEFLATED) as writer:
        for name, source in files.items():
            _same_file(source, index[name]["sha256"])
            writer.write(source, name)
        writer.writestr("review.json", content)
    digest = sha256_file(path)
    with ZipFile(path) as reader:
        if (reader.namelist() != [*files, "review.json"] or reader.read("review.json") != content
                or any(reader.getinfo(name).file_size != data["bytes"]
                       or sha256(reader.read(name)).hexdigest() != data["sha256"] for name, data in index.items())):
            raise ValueError("审图包回读失败。")
    return digest


def review_solid_and_fills(
    path: Path | str, output_dir: Path | str, *, project_name: str | None = None,
    drawing_number: str = "HLR-3D-01", sheet_size: str = "A3", scale: str = "auto",
) -> dict[str, Any]:
    """Publish one review bundle without dropping any verified independent face."""
    from cad_skill_core.cad_drivers.native_ops import _publish_output_safe

    source = Path(path).expanduser().resolve(strict=True)
    if source.suffix.lower() != ".catpart":
        raise ValueError("review_solid_and_fills requires one native CATPart")
    with resolve_catia_source(source, stage_parent=output_dir, _include_planar_fills=True,
                              _separate_review=True) as (mixed, info):
        stage = mixed.parent
        solid = stage / "solid-only.step"
        evidence = _verify_pair(mixed, solid, info)
        geo = info["geometry"]
        repair = info["conversion"]["repairs"][-1]
        solid_sha = repair["solid_step_sha256"]
        count = geo["sheet_count"]
        projection = project_external_3d_file_to_2d(
            solid, stage / "drawing", project_name=project_name or "实体与独立平面片复核",
            drawing_number=drawing_number, sheet_size=sheet_size, scale=scale, _separate_sheet_count=count,
        )
        dxf, dxf_sha = _verify_sheet(projection, stage / "drawing", solid_sha, count, evidence["bbox_mm"])
        summary = {
            "excluded_planar_face_count": count, "excluded_auxiliary_curve_count": geo["auxiliary_curve_count"],
            "solid_face_count": geo["solid_face_count"], "dimensions": 3,
            "sheet_size": projection["sheet_size"], "scale": projection["scale"], "views": projection["views"],
        }
        warnings = list(dict.fromkeys([*info["warnings"], *projection["warnings"]]))
        files = {"with-fills.step": mixed, "solid-only.step": solid, "solid-only.dxf": dxf}
        hashes = (info["step_sha256"], solid_sha, dxf_sha)
        report = {
            "schema": "cad-catpart-review/v1", "status": "partial", "review_required": True,
            "source_sha256": info["source_sha256"], "native_geometry_read": True,
            "geometry_equivalence_verified": False, "visibility_verified": False, "pmi_verified": False,
            "projection_scope": "solid_envelope_only", "drawing_number": drawing_number,
            "summary": summary, "solid": evidence, "excluded_sheets": geo["sheets"],
            "native_fill_inventory": info["conversion"]["native_fill_inventory"], "repair": repair,
            "sheet_intersection_classified": False, "sheet_within_solid_tolerance": geo["sheet_within_solid_tolerance"],
            "warnings": warnings,
            "files": {name: {"bytes": files[name].stat().st_size, "sha256": digest}
                      for name, digest in zip(files, hashes)},
        }
        archive = stage / "review-solid-and-fills.zip"
        digest = _archive(archive, files, report)
        _same_file(source, info["source_sha256"])
        output = _publish_output_safe(archive, stage.parent / archive.name, expected_sha256=digest)
        return {k: report[k] for k in ("schema", "status", "review_required", "summary", "source_sha256",
                                       "projection_scope", "warnings")} | {
            "output_bundle_path": str(output), "bundle_sha256": digest,
        }
