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

EXPECTED_HVAC_SHEET_SPECS: tuple[tuple[str, str, str], ...] = (
    ("plan_1f", "暖施-01", "首层供暖平面图"),
    ("plan_2_4f", "暖施-02", "二至四层供暖平面图"),
    ("plan_5f", "暖施-03", "五层供暖平面图"),
    ("axonometric", "暖施-04", "供暖系统轴测图"),
    ("notes_schedule", "暖施-05", "供暖设计施工说明及设备材料表"),
)

_GEOM_DXF_TYPES = frozenset({"LINE", "LWPOLYLINE", "POLYLINE", "CIRCLE", "ARC", "INSERT"})


def _infer_hvac_sheet_role(doc: ezdxf.document.Drawing, path: Path, joined_text: str) -> str:
    try:
        if "ACAD_CAD_SKILL" in doc.rootdict:
            xrec = doc.rootdict["ACAD_CAD_SKILL"]
            if "hvac_sheet_summary" in xrec:
                meta = json.loads(str(xrec["hvac_sheet_summary"].dxf.text))
                pm = str(meta.get("plan_mode") or "")
                if pm == "ground_1f":
                    return "plan_1f"
                if pm == "standard_2_4f":
                    return "plan_2_4f"
                if pm == "top_5f":
                    return "plan_5f"
                if pm in {"axonometric", "notes_schedule"}:
                    return pm
    except Exception:
        pass

    stem = path.name
    if "暖施-01" in stem or "首层供暖平面" in stem or "首层供暖平面" in joined_text:
        return "plan_1f"
    if "暖施-02" in stem or "标准层供暖平面" in stem or "二至四层供暖平面" in joined_text:
        return "plan_2_4f"
    if "暖施-03" in stem or "五层供暖平面" in stem or "顶层供暖平面" in joined_text:
        return "plan_5f"
    if "暖施-04" in stem or "轴测" in stem or "系统轴测图说明" in joined_text:
        return "axonometric"
    if "暖施-05" in stem or "设备材料表" in stem or "主要设备及材料汇总表" in joined_text or "主要设计参数汇总表" in joined_text:
        return "notes_schedule"
    return "general"


def _count_hvac_geometry_by_category(doc: ezdxf.document.Drawing) -> dict[str, int]:
    counts = {
        "supply_main_pipes": 0,
        "return_main_pipes": 0,
        "branch_pipes": 0,
        "supply_risers": 0,
        "return_risers": 0,
        "radiators": 0,
        "valves_and_equip": 0,
        "table_and_frame_lines": 0,
    }
    for ent in doc.modelspace():
        if not ent.is_alive:
            continue
        dt = ent.dxftype()
        if dt not in _GEOM_DXF_TYPES:
            continue
        lyr = str(ent.dxf.get("layer", "0") or "0").upper()
        if lyr == "HVAC-PIPE-SUPP" and dt in {"LINE", "LWPOLYLINE", "POLYLINE"}:
            counts["supply_main_pipes"] += 1
        elif lyr in {"HVAC-PIPE-RETN", "HVAC-PIPE-RETN-TOTAL"} and dt in {"LINE", "LWPOLYLINE", "POLYLINE"}:
            counts["return_main_pipes"] += 1
        elif lyr in {"HVAC-BRANCH-SUPP", "HVAC-BRANCH-RETN"} and dt in {"LINE", "LWPOLYLINE", "POLYLINE"}:
            counts["branch_pipes"] += 1
        elif lyr == "HVAC-RISER-SUPP" and dt in {"CIRCLE", "LINE", "LWPOLYLINE"}:
            counts["supply_risers"] += 1
        elif lyr == "HVAC-RISER-RETN" and dt in {"CIRCLE", "LINE", "LWPOLYLINE"}:
            counts["return_risers"] += 1
        elif lyr == "HVAC-RADIATOR" and dt in {"LWPOLYLINE", "POLYLINE", "LINE", "INSERT"}:
            counts["radiators"] += 1
        elif lyr in {"HVAC-VALVE", "HVAC-EQUIP"} and dt in {"INSERT", "LWPOLYLINE", "POLYLINE", "CIRCLE"}:
            counts["valves_and_equip"] += 1
        elif lyr in {"FRAME", "THIN"} and dt in {"LINE", "LWPOLYLINE", "POLYLINE"}:
            counts["table_and_frame_lines"] += 1
    return counts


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
    sheet_role: str = "auto",
    expected_riser_count: int | None = None,
    expected_radiator_count: int | None = None,
    expected_supply_main_count: int | None = None,
    expected_return_main_count: int | None = None,
    expected_text_Snippets: Sequence[str] = (),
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

    for req_snip in expected_text_Snippets:
        if req_snip and req_snip not in joined_text:
            issues.append(
                {
                    "code": "STALE_OR_MISSING_PIPE_PARAMETER_CALLOUT",
                    "severity": "error",
                    "message": f"{path.name}: 未找到与当前模型一致的管段标注文本 {req_snip!r}",
                }
            )

    # 5. Actual plotted HVAC geometry verification per sheet role (catches deleted pipes, risers, or radiators!)
    resolved_role = _infer_hvac_sheet_role(doc, path, joined_text) if sheet_role == "auto" else sheet_role
    geom_counts = _count_hvac_geometry_by_category(doc)
    missing_components: list[str] = []

    min_risers = max(1, expected_riser_count) if expected_riser_count is not None else max(1, len(expected_riser_ids))
    min_rads = max(0, expected_radiator_count) if expected_radiator_count is not None else 1
    min_supp_mains = max(1, expected_supply_main_count) if expected_supply_main_count is not None else 1
    min_retn_mains = max(1, expected_return_main_count) if expected_return_main_count is not None else 1

    if resolved_role == "plan_1f":
        if geom_counts["return_main_pipes"] < min_retn_mains:
            missing_components.append(f"回水/总回水干管图元(实绘 {geom_counts['return_main_pipes']} < 预期 {min_retn_mains})")
        if geom_counts["supply_risers"] < min_risers or geom_counts["return_risers"] < min_risers:
            missing_components.append(
                f"立管圆图元(供水 {geom_counts['supply_risers']}/回水 {geom_counts['return_risers']} < 预期 {min_risers})"
            )
        if min_rads > 0 and geom_counts["radiators"] < min_rads:
            missing_components.append(f"散热器图元(实绘 {geom_counts['radiators']} < 预期 {min_rads})")
        exp_br_1f = min_risers + 2 * min_rads
        if geom_counts["branch_pipes"] < exp_br_1f:
            missing_components.append(f"回水立管/散热器支管图元(实绘 {geom_counts['branch_pipes']} < 预期 {exp_br_1f})")
    elif resolved_role == "plan_2_4f":
        if geom_counts["supply_risers"] < min_risers or geom_counts["return_risers"] < min_risers:
            missing_components.append(
                f"立管圆图元(供水 {geom_counts['supply_risers']}/回水 {geom_counts['return_risers']} < 预期 {min_risers})"
            )
        if min_rads > 0 and geom_counts["radiators"] < min_rads:
            missing_components.append(f"散热器图元(实绘 {geom_counts['radiators']} < 预期 {min_rads})")
        if min_rads > 0 and geom_counts["branch_pipes"] < 2 * min_rads:
            missing_components.append(f"散热器供回水支管图元(实绘 {geom_counts['branch_pipes']} < 预期 {2 * min_rads})")
    elif resolved_role == "plan_5f":
        if geom_counts["supply_main_pipes"] < min_supp_mains:
            missing_components.append(f"供水干管图元(实绘 {geom_counts['supply_main_pipes']} < 预期 {min_supp_mains})")
        if geom_counts["supply_risers"] < min_risers or geom_counts["return_risers"] < min_risers:
            missing_components.append(
                f"立管圆图元(供水 {geom_counts['supply_risers']}/回水 {geom_counts['return_risers']} < 预期 {min_risers})"
            )
        if min_rads > 0 and geom_counts["radiators"] < min_rads:
            missing_components.append(f"散热器图元(实绘 {geom_counts['radiators']} < 预期 {min_rads})")
        exp_br_5f = min_risers + 2 * min_rads
        if geom_counts["branch_pipes"] < exp_br_5f:
            missing_components.append(f"供水立管/散热器支管图元(实绘 {geom_counts['branch_pipes']} < 预期 {exp_br_5f})")
    elif resolved_role == "axonometric":
        if geom_counts["supply_main_pipes"] < min_supp_mains:
            missing_components.append(f"轴测供水干管图元(实绘 {geom_counts['supply_main_pipes']} < 预期 {min_supp_mains})")
        if geom_counts["return_main_pipes"] < min_retn_mains:
            missing_components.append(f"轴测回水/总回水干管图元(实绘 {geom_counts['return_main_pipes']} < 预期 {min_retn_mains})")
        if geom_counts["supply_risers"] < min_risers or geom_counts["return_risers"] < min_risers:
            missing_components.append(
                f"轴测立管竖线图元(供水 {geom_counts['supply_risers']}/回水 {geom_counts['return_risers']} < 预期 {min_risers})"
            )
        if geom_counts["radiators"] < min_rads:
            missing_components.append(f"轴测散热器图元(实绘 {geom_counts['radiators']} < 预期 {min_rads})")
        if geom_counts["branch_pipes"] < 2 * min_risers:
            missing_components.append(f"轴测连接支管图元(实绘 {geom_counts['branch_pipes']} < 预期 {2 * min_risers})")
    elif resolved_role == "notes_schedule":
        legend_geom = geom_counts["supply_main_pipes"] + geom_counts["return_main_pipes"] + geom_counts["radiators"]
        if legend_geom < 3:
            missing_components.append(f"图例管线/散热器图形符号(实绘 {legend_geom} < 3)")
        if geom_counts["table_and_frame_lines"] < 10:
            missing_components.append(f"汇总表与图框网格线图元(实绘 {geom_counts['table_and_frame_lines']} < 10)")
    else:
        total_pipes = geom_counts["supply_main_pipes"] + geom_counts["return_main_pipes"] + geom_counts["branch_pipes"]
        total_risers = geom_counts["supply_risers"] + geom_counts["return_risers"]
        if total_pipes == 0:
            missing_components.append("供回水管线图元(0)")
        if total_risers == 0:
            missing_components.append("立管图元(0)")
        if geom_counts["radiators"] == 0:
            missing_components.append("散热器图元(0)")

    if missing_components:
        issues.append(
            {
                "code": "MISSING_HVAC_GEOMETRY_ENTITIES",
                "severity": "error",
                "sheet": path.name,
                "sheet_role": resolved_role,
                "missing_components": missing_components,
                "message": f"{path.name} ({resolved_role}): 缺失实际绘出的暖通几何实体：{', '.join(missing_components)}",
            }
        )

    return {
        "dxf_path": str(path),
        "sheet_role": resolved_role,
        "entity_count": len(doc.modelspace()),
        "editable_text_count": len(texts),
        "geometry_counts": geom_counts,
        "missing_components": missing_components,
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
    expected_sheet_keys: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Run full topological, per-sheet CAD, and cross-sheet consistency verification across all HVAC sheets."""
    topo_res = validate_heating_network_model(model)
    riser_ids = [r.riser_id for r in model.risers]
    supp_segs = [s for s in model.pipe_segments if s.role == "supply_main"]
    retn_segs = [s for s in model.pipe_segments if s.role in {"return_main", "total_return_main"}]
    supp_dns = sorted({s.dn for s in supp_segs})
    retn_dns = sorted({s.dn for s in retn_segs})
    z1_seg = next((s for s in model.pipe_segments if s.segment_id.upper() == "Z1"), None) or next(
        (s for s in model.pipe_segments if s.role == "total_return_main"), None
    )

    spec_by_key = {k: (dwg_no, desc) for k, dwg_no, desc in EXPECTED_HVAC_SHEET_SPECS}
    req_keys = list(expected_sheet_keys) if expected_sheet_keys is not None else [k for k, _, _ in EXPECTED_HVAC_SHEET_SPECS]

    sheet_reports: dict[str, Any] = {}
    cross_issues: list[dict[str, Any]] = list(topo_res["issues"])
    missing_sheets: list[dict[str, str]] = []

    for req_k in req_keys:
        dwg_no, desc = spec_by_key.get(req_k, (req_k, req_k))
        cand_path = sheet_dxfs.get(req_k)
        if cand_path is None or not Path(cand_path).is_file():
            missing_sheets.append({"sheet_key": req_k, "drawing_no": dwg_no, "title": desc})
            cross_issues.append(
                {
                    "code": "MISSING_EXPECTED_HVAC_SHEET",
                    "severity": "error",
                    "sheet_key": req_k,
                    "drawing_no": dwg_no,
                    "message": f"图集缺失必选图纸 {dwg_no}（{desc}, key={req_k}）",
                }
            )

    rads_1f = sum(1 for r in model.radiators if r.floor == 1)
    rads_2f = sum(1 for r in model.radiators if r.floor == 2)
    rads_5f = sum(1 for r in model.radiators if r.floor == 5)
    rads_all = len(model.radiators)

    for key, path in sheet_dxfs.items():
        if not Path(path).is_file():
            continue
        is_plan = key in {"plan_1f", "plan_2_4f", "plan_5f"}
        is_axon = key == "axonometric"
        req_risers = riser_ids
        req_dns: list[str] = []
        req_snippets: list[str] = []
        exp_rads: int | None = None
        exp_supp_cnt: int | None = None
        exp_retn_cnt: int | None = None

        if key == "plan_1f":
            req_dns = [*retn_dns, "DN15"]
            exp_rads = rads_1f
            exp_retn_cnt = len(retn_segs)
            if z1_seg is not None:
                req_snippets = [
                    f"{z1_seg.segment_id}: {z1_seg.dn}",
                    f"L={z1_seg.nominal_length_m:g}m",
                    f"i={z1_seg.slope:g}",
                ]
        elif key == "plan_2_4f":
            req_dns = ["DN20", "DN15"]
            exp_rads = rads_2f
        elif key == "plan_5f":
            req_dns = [*supp_dns, "DN15"]
            exp_rads = rads_5f
            exp_supp_cnt = len(supp_segs)
        elif is_axon:
            req_dns = sorted({*supp_dns, *retn_dns, "DN20", "DN15"})
            exp_rads = rads_all
            exp_supp_cnt = len(supp_segs)
            exp_retn_cnt = len(retn_segs)
            if z1_seg is not None:
                req_snippets = [
                    f"{z1_seg.segment_id}: {z1_seg.dn}",
                    f"L={z1_seg.nominal_length_m:g}m",
                    f"i={z1_seg.slope:g}",
                ]

        rep = audit_single_hvac_dxf(
            path,
            expected_riser_ids=req_risers,
            expected_pipe_dns=req_dns,
            require_arch_layers=is_plan,
            sheet_role=key if key in spec_by_key else "auto",
            expected_riser_count=len(riser_ids),
            expected_radiator_count=exp_rads,
            expected_supply_main_count=exp_supp_cnt,
            expected_return_main_count=exp_retn_cnt,
            expected_text_Snippets=req_snippets,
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
        "missing_sheets": missing_sheets,
        "original_dwg_intact": orig_dwg_intact,
        "topology_validation": topo_res,
        "sheets": sheet_reports,
        "issues": cross_issues,
    }
