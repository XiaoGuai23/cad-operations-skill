"""Automated GB/T 50114-2010 quality, font, collision, and cross-sheet engineering logic auditor for HVAC CAD sets."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
import json
from pathlib import Path
import re
from typing import Any

import ezdxf

from cad_skill_core.fonts.style_map import _font_covers_text, build_auto_style_font_map_for_doc

from .models import HeatingNetworkModel, validate_heating_network_model
from .symbols import estimate_text_box_mm, export_hvac_sheet_pdf_png, merge_pdf_sheets


_GARBLED_CHARS = frozenset({"\ufffd", "\u25a1"})
_SUSPICIOUS_QMARK_RE = re.compile(r"[\u4e00-\u9fff]\?|\?[\u4e00-\u9fff]|\?\?")


def _collect_doc_texts(doc: ezdxf.document.Drawing) -> list[dict[str, Any]]:
    msp = doc.modelspace()
    items: list[dict[str, Any]] = []
    for ent in msp:
        if not ent.is_alive:
            continue
        dt = ent.dxftype()
        if dt == "TEXT":
            txt = str(ent.dxf.get("text", "") or "")
            ins = ent.dxf.get("insert", (0.0, 0.0, 0.0))
            ap = ent.dxf.get("align_point", None)
            halign = int(ent.dxf.get("halign", 0))
            valign = int(ent.dxf.get("valign", 0))
            px, py = (float(ap.x), float(ap.y)) if (ap is not None and (halign != 0 or valign != 0)) else (float(ins.x), float(ins.y))
            align_mode = "LEFT"
            if halign == 1 and valign == 2:
                align_mode = "MIDDLE_CENTER"
            elif halign in {1, 4}:
                align_mode = "CENTER"
            elif halign == 2:
                align_mode = "RIGHT"
            items.append(
                {
                    "handle": str(ent.dxf.handle),
                    "layer": str(ent.dxf.get("layer", "0")),
                    "style": str(ent.dxf.get("style", "Standard")),
                    "text": txt,
                    "x": px,
                    "y": py,
                    "height": float(ent.dxf.get("height", 2.5)),
                    "rotation": float(ent.dxf.get("rotation", 0.0)),
                    "align": align_mode,
                }
            )
        elif dt == "INSERT":
            for att in getattr(ent, "attribs", ()):
                txt = str(att.dxf.get("text", "") or "")
                ins = att.dxf.get("insert", (0.0, 0.0, 0.0))
                items.append(
                    {
                        "handle": str(att.dxf.handle),
                        "layer": str(att.dxf.get("layer", "0")),
                        "style": str(att.dxf.get("style", "Standard")),
                        "text": txt,
                        "x": float(ins.x),
                        "y": float(ins.y),
                        "height": float(att.dxf.get("height", 2.5)),
                        "rotation": float(att.dxf.get("rotation", 0.0)),
                        "align": "LEFT",
                    }
                )
    return items


def audit_single_hvac_dxf(
    dxf_path: Path,
    *,
    expected_riser_ids: Sequence[str] = (),
    expected_pipe_dns: Sequence[str] = (),
    require_arch_layers: bool = False,
) -> dict[str, Any]:
    """Audit a single HVAC DXF sheet for structure, GB/T 50114 layers, font glyph coverage, and label collisions."""
    path = Path(dxf_path).expanduser().resolve(strict=True)
    doc = ezdxf.readfile(path)
    aud = doc.audit()
    issues: list[dict[str, Any]] = []

    if aud.has_errors:
        issues.append(
            {
                "code": "DXF_AUDIT_ERROR",
                "severity": "error",
                "message": f"{path.name}: ezdxf audit 发现 {len(aud.errors)} 处结构错误",
            }
        )

    # 1. Layer & B&W linetype differentiation check (Sec 9.1)
    layers = {str(lyr.dxf.name): lyr for lyr in doc.layers}
    if "HVAC-PIPE-SUPP" not in layers or "HVAC-PIPE-RETN" not in layers:
        issues.append({"code": "MISSING_HVAC_PIPE_LAYERS", "severity": "error", "message": f"{path.name}: 缺少供回水专业独立图层"})
    else:
        supp_lt = str(layers["HVAC-PIPE-SUPP"].dxf.linetype).upper()
        retn_lt = str(layers["HVAC-PIPE-RETN"].dxf.linetype).upper()
        supp_lw = int(layers["HVAC-PIPE-SUPP"].dxf.lineweight)
        if supp_lt == retn_lt:
            issues.append(
                {
                    "code": "BW_LINETYPE_INDISTINGUISHABLE",
                    "severity": "error",
                    "message": f"{path.name}: 供水与回水图层使用了相同线型 ({supp_lt})，黑白打印无法区分",
                }
            )
        if supp_lw < 50:
            issues.append(
                {
                    "code": "MAIN_PIPE_LINEWEIGHT_TOO_THIN",
                    "severity": "warning",
                    "message": f"{path.name}: 供水干管线宽 ({supp_lw}/100mm) 小于 0.50mm 粗线标准",
                }
            )

    if require_arch_layers:
        arch_ent_count = sum(1 for e in doc.modelspace() if str(e.dxf.get("layer", "")).startswith("ARCH-"))
        if arch_ent_count < 20:
            issues.append(
                {
                    "code": "ARCH_BASEMAP_MISSING_OR_EMPTY",
                    "severity": "error",
                    "message": f"{path.name}: 建筑底图图层 (ARCH-*) 图元数量异常偏少 ({arch_ent_count})",
                }
            )

    # 2. Editable text & Chinese/special character glyph check (Sec 9.2)
    texts = _collect_doc_texts(doc)
    if len(texts) < 10:
        issues.append(
            {
                "code": "EDITABLE_TEXT_MISSING",
                "severity": "error",
                "message": f"{path.name}: 可编辑 TEXT/ATTRIB 数量过少 ({len(texts)})，疑似漏标或文字被炸碎为轮廓",
            }
        )

    style_map = build_auto_style_font_map_for_doc(doc)
    all_chars: set[str] = set()
    for t in texts:
        raw_s = t["text"]
        all_chars.update(ch for ch in raw_s if ch.isprintable() and not ch.isspace())
        if any(ch in _GARBLED_CHARS for ch in raw_s) or _SUSPICIOUS_QMARK_RE.search(raw_s):
            issues.append(
                {
                    "code": "GARBLED_TEXT_DETECTED",
                    "severity": "error",
                    "message": f"{path.name}: 检测到乱码或问号字符：{raw_s!r} (handle={t['handle']})",
                }
            )

    for st_name, font_file in style_map.items():
        if st_name in {"hvac_text", "hvac_title", "arch_style"}:
            style_chars = {
                ch
                for t in texts
                if str(t.get("style", "")).lower() == st_name.lower()
                for ch in t["text"]
                if ch.isprintable() and not ch.isspace()
            }
            if style_chars and not _font_covers_text(Path(font_file), style_chars):
                issues.append(
                    {
                        "code": "FONT_MISSING_GLYPHS",
                        "severity": "error",
                        "message": f"{path.name}: 样式 {st_name} 映射字体 {font_file} 未完整覆盖图中工程字符",
                    }
                )

    # 3. HVAC horizontal TEXT-to-TEXT overlap check (Sec 9.3)
    hvac_horiz_boxes: list[tuple[tuple[float, float, float, float], dict[str, Any]]] = []
    for t in texts:
        if t["layer"] == "HVAC-TEXT" and abs(t["rotation"]) < 1.0 and t["text"].strip():
            # Shrink pad slightly so adjacent table rows don't false-trigger
            box = estimate_text_box_mm(t["text"], t["x"], t["y"], t["height"], align=t["align"], pad=-0.08 * t["height"])
            hvac_horiz_boxes.append((box, t))

    overlap_pairs: list[dict[str, Any]] = []
    for i in range(len(hvac_horiz_boxes)):
        b1, t1 = hvac_horiz_boxes[i]
        for j in range(i + 1, len(hvac_horiz_boxes)):
            b2, t2 = hvac_horiz_boxes[j]
            ix = min(b1[2], b2[2]) - max(b1[0], b2[0])
            iy = min(b1[3], b2[3]) - max(b1[1], b2[1])
            if ix > 0.15 * min(t1["height"], t2["height"]) and iy > 0.20 * min(t1["height"], t2["height"]):
                overlap_pairs.append(
                    {
                        "h1": t1["handle"],
                        "t1": t1["text"],
                        "h2": t2["handle"],
                        "t2": t2["text"],
                    }
                )
    if overlap_pairs:
        issues.append(
            {
                "code": "HVAC_TEXT_OVERLAP",
                "severity": "warning",
                "message": f"{path.name}: 检测到 {len(overlap_pairs)} 处专业标注文字轻微重叠",
                "details": overlap_pairs[:10],
            }
        )

    # 4. Riser ID & Pipe Diameter Completeness Check (Sec 9.4)
    joined_text = "\n".join(t["text"] for t in texts)
    missing_risers = [
        rid
        for rid in expected_riser_ids
        if not re.search(rf"(?<![A-Za-z0-9]){re.escape(rid)}(?![0-9])", joined_text)
    ]
    if missing_risers:
        issues.append(
            {
                "code": "MISSING_RISER_CALLOUTS",
                "severity": "error",
                "message": f"{path.name}: 缺失立管编号标注：{missing_risers}",
            }
        )

    missing_dns = [dn for dn in expected_pipe_dns if dn not in joined_text]
    if missing_dns:
        issues.append(
            {
                "code": "MISSING_PIPE_DIAMETER_CALLOUTS",
                "severity": "error",
                "message": f"{path.name}: 缺失管径标注：{missing_dns}",
            }
        )

    return {
        "dxf_path": str(path),
        "entity_count": len(doc.modelspace()),
        "editable_text_count": len(texts),
        "text_overlap_count": len(overlap_pairs),
        "style_font_map": {k: v for k, v in style_map.items() if k in {"hvac_text", "hvac_title", "arch_style"}},
        "passed": not any(i["severity"] == "error" for i in issues),
        "issues": issues,
    }


def audit_hvac_drawing_set(
    model: HeatingNetworkModel,
    sheet_dxfs: Mapping[str, Path],
    *,
    original_dwg_path: Path | None = None,
    expected_original_dwg_sha256: str | None = None,
) -> dict[str, Any]:
    """Run full topological, per-sheet CAD, and cross-sheet consistency verification across all HVAC sheets."""
    topo_res = validate_heating_network_model(model)
    riser_ids = [r.riser_id for r in model.risers]
    supp_dns = sorted({s.dn for s in model.pipe_segments if s.role == "supply_main"})
    retn_dns = sorted({s.dn for s in model.pipe_segments if s.role in {"return_main", "total_return_main"}})

    sheet_reports: dict[str, Any] = {}
    cross_issues: list[dict[str, Any]] = list(topo_res["issues"])

    for key, path in sheet_dxfs.items():
        is_plan = key in {"plan_1f", "plan_2_4f", "plan_5f"}
        is_axon = key == "axonometric"
        req_risers = riser_ids if (is_plan or is_axon) else riser_ids
        req_dns: list[str] = []
        if key == "plan_1f":
            req_dns = [*retn_dns, "DN15"]
        elif key == "plan_2_4f":
            req_dns = ["DN20", "DN15"]
        elif key == "plan_5f":
            req_dns = [*supp_dns, "DN15"]
        elif is_axon:
            req_dns = sorted({*supp_dns, *retn_dns, "DN20", "DN15"})

        rep = audit_single_hvac_dxf(
            path,
            expected_riser_ids=req_risers,
            expected_pipe_dns=req_dns,
            require_arch_layers=is_plan,
        )
        sheet_reports[key] = rep
        cross_issues.extend(rep["issues"])

    # Verify original architectural DWG file was never modified (Sec 4.4 & Sec 9.4)
    orig_dwg_intact = True
    if original_dwg_path is not None and expected_original_dwg_sha256:
        actual_sha = hashlib.sha256(Path(original_dwg_path).read_bytes()).hexdigest()
        if actual_sha.lower() != expected_original_dwg_sha256.lower():
            orig_dwg_intact = False
            cross_issues.append(
                {
                    "code": "ORIGINAL_DWG_MODIFIED",
                    "severity": "error",
                    "message": f"原始建筑底图文件 SHA-256 发生变化：{actual_sha} != {expected_original_dwg_sha256}",
                }
            )

    errors = [i for i in cross_issues if i["severity"] == "error"]
    warnings_list = [i for i in cross_issues if i["severity"] == "warning"]
    return {
        "schema": "hvac-drawing-set-audit/v1",
        "overall_passed": len(errors) == 0,
        "error_count": len(errors),
        "warning_count": len(warnings_list),
        "original_dwg_intact": orig_dwg_intact,
        "topology_validation": topo_res,
        "sheets": sheet_reports,
        "issues": cross_issues,
    }
