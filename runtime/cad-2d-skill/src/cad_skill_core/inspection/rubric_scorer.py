"""100-point engineering CAD rubric scorer inspired by cad-1000-hours rubrics.json.

Evaluates both generated task DXFs and arbitrary user-uploaded DXF files across:
1. Built-in 5-dimension GB/T & ISO 100-point engineering quality rubric;
2. Optional cad-1000-hours compatible `rubrics.json` task-specific criteria list.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from math import hypot, isclose, isfinite
from pathlib import Path
import re
from typing import Any, Mapping

from ezdxf import bbox

from cad_skill_core.inspection.native_editability import inspect_native_editability


@dataclass(frozen=True, slots=True)
class RubricDimensionScore:
    dimension_id: str
    title_zh: str
    score: float
    max_score: float
    passed_checks: tuple[str, ...]
    deductions: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CustomCriterionResult:
    criterion_id: str
    description: str
    weight: float
    earned: float
    passed: bool
    detail: str
    status: str = "passed"  # "passed" | "failed" | "unevaluated"


@dataclass(frozen=True, slots=True)
class RubricScoreReport:
    total_score: float
    max_score: float
    grade: str
    grade_label_zh: str
    entity_count: int
    dimensions: tuple[RubricDimensionScore, ...]
    custom_criteria: tuple[CustomCriterionResult, ...]
    recommendations: tuple[str, ...]
    native_editability: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _grade_for_score(pct: float) -> tuple[str, str]:
    if pct >= 92.0:
        return "S", "卓越交付级"
    if pct >= 82.0:
        return "A", "优良工程级"
    if pct >= 70.0:
        return "B", "合格审阅级"
    if pct >= 60.0:
        return "C", "待局部整改"
    return "D", "需返工修正"


def score_dxf_drawing(
    dxf_path: Path,
    *,
    audit_json_path: Path | None = None,
    custom_rubric: Mapping[str, Any] | list[Mapping[str, Any]] | None = None,
) -> RubricScoreReport:
    """Compute a deterministic 0-100 engineering quality score for a DXF file."""
    return _score_dxf(dxf_path, audit_json_path=audit_json_path, custom_rubric=custom_rubric)


def _score_dxf(
    dxf_path: Path, *, draft_document=None, audit_json_path: Path | None = None,
    custom_rubric: Mapping[str, Any] | list[Mapping[str, Any]] | None = None,
) -> RubricScoreReport:
    """Only an in-progress draft or lightweight review may reuse a parsed document.

    The auditor can repair entities. Give it its own copy and leave both the
    generation object and the shared read-only cache untouched. Formal scoring
    always goes through score_dxf_drawing and reopens the saved file.
    """
    from copy import deepcopy
    path = Path(dxf_path)
    from ..dxf_safety import read_dxf_private
    from ..revision.common import sha256_file
    from .workflow_records import read_object

    path = path.expanduser().resolve(strict=True)
    digest = sha256_file(path)
    doc = read_dxf_private(path) if draft_document is None else deepcopy(draft_document)
    native_editability = inspect_native_editability(doc)
    msp = doc.modelspace()
    entities = list(msp)

    audit_data: dict[str, Any] | None = None
    version = re.fullmatch(r"drawing(-v\d+)?\.dxf", path.name)
    suffix = (version[1] or "") if version else ""
    cand_audit = Path(audit_json_path) if audit_json_path else path.parent / f"audit{suffix}.json"
    if cand_audit.is_file():
        try:
            data = read_object(cand_audit.absolute())
            if (any(a.get("sha256") == digest and Path(str(a.get("path", ""))).name == path.name
                    for a in data.get("artifacts", []) if isinstance(a, dict))
                    and isinstance(data.get("issues"), list)
                    and all(isinstance(i,dict) for i in data["issues"])):
                audit_data = data
        except (OSError, ValueError, TypeError, RecursionError):
            audit_data = None

    recommendations: list[str] = []

    # ------------------------------------------------------------------
    # 1. Geometry & Topology Health (25 pts)
    # ------------------------------------------------------------------
    g_score = 25.0
    g_pass: list[str] = []
    g_ded: list[str] = []

    ez_auditor = doc.audit()
    if not ez_auditor.errors:
        g_pass.append("DXF 底层拓扑结构审计零错误")
    else:
        loss = min(12.0, 4.0 * len(ez_auditor.errors))
        g_score -= loss
        g_ded.append(f"DXF 底层审计发现 {len(ez_auditor.errors)} 处错误 (-{loss:g})")
        recommendations.append("修复损坏或悬空的 DXF 图元句柄与表引用。")

    degenerate_count = 0
    closed_outline_count = 0
    for ent in entities:
        dt = ent.dxftype()
        if dt == "LINE":
            s, e = ent.dxf.start, ent.dxf.end
            if hypot(float(e.x - s.x), float(e.y - s.y)) < 1e-6:
                degenerate_count += 1
        elif dt in {"CIRCLE", "ARC"}:
            if float(ent.dxf.radius) <= 1e-6:
                degenerate_count += 1
            elif dt == "CIRCLE":
                closed_outline_count += 1
        elif dt == "LWPOLYLINE" and ent.closed:
            closed_outline_count += 1

    if degenerate_count == 0:
        g_pass.append("零退化零长线段与零半径圆弧")
    else:
        loss = min(7.0, 2.5 * degenerate_count)
        g_score -= loss
        g_ded.append(f"存在 {degenerate_count} 个零长度/退化几何图元 (-{loss:g})")
        recommendations.append("清理零长度线段或极小退化圆弧。")

    if closed_outline_count > 0 or len(entities) >= 15:
        g_pass.append(f"包含 {closed_outline_count} 个闭合几何轮廓/圆特征")
    else:
        g_score -= 6.0
        g_ded.append("缺少闭合主轮廓多段线或圆特征 (-6)")

    dim_geom = RubricDimensionScore(
        "geometry_topology",
        "几何与拓扑健康度",
        round(max(0.0, g_score), 1),
        25.0,
        tuple(g_pass),
        tuple(g_ded),
    )

    # ------------------------------------------------------------------
    # 2. GB/T & ISO Layer and Lineweight Hierarchy (20 pts)
    # ------------------------------------------------------------------
    l_score = 20.0
    l_pass: list[str] = []
    l_ded: list[str] = []

    used_layers = {str(ent.dxf.get("layer", "0")).upper() for ent in entities}
    non_zero_layers = used_layers - {"0", "DEFPOINTS"}
    if len(non_zero_layers) >= 3:
        l_pass.append(f"语义图层划分清晰（使用 {len(non_zero_layers)} 个专业图层）")
    elif len(non_zero_layers) >= 1:
        l_score -= 4.0
        l_ded.append(f"语义图层较少（仅 {len(non_zero_layers)} 个非 0 图层, -4）")
        recommendations.append("按国标将粗实线轮廓、中心线、虚线、剖面线与尺寸标注分置独立图层。")
    else:
        l_score -= 10.0
        l_ded.append("所有图元均堆叠在默认 0 图层 (-10)")
        recommendations.append("避免将全部工程图元画在 0 层，建议建立 OUTLINE / CENTER / HIDDEN / DIM 图层。")

    defined_lws = [
        int(doc.layers.get(name).dxf.get("lineweight", -3))
        for name in {lyr.dxf.name for lyr in doc.layers}
        if int(doc.layers.get(name).dxf.get("lineweight", -3)) > 0
    ]
    if len(set(defined_lws)) >= 2:
        l_pass.append("具备粗细有别的工程线宽层级（粗实线 > 细实线）")
    elif len(defined_lws) == 1:
        l_score -= 4.0
        l_ded.append("全图仅单一线宽，缺乏粗细层次 (-4)")
    else:
        l_score -= 8.0
        l_ded.append("图层未显式配置毫米级工程线宽 (-8)")

    dim_layers = RubricDimensionScore(
        "layers_and_lineweights",
        "国标图层与线宽规范度",
        round(max(0.0, l_score), 1),
        20.0,
        tuple(l_pass),
        tuple(l_ded),
    )

    # ------------------------------------------------------------------
    # 3. Sheet Composition & Orthographic View Consistency (20 pts)
    # ------------------------------------------------------------------
    v_score = 20.0
    v_pass: list[str] = []
    v_ded: list[str] = []

    # A suppressed label may have no text midpoint for ezdxf to decompose.
    ext = bbox.extents(e for e in entities if e.dxftype() != "DIMENSION" or e.dxf.hasattr("text_midpoint"))
    span_x = float(ext.extmax.x - ext.extmin.x) if ext.has_data else 0.0
    span_y = float(ext.extmax.y - ext.extmin.y) if ext.has_data else 0.0
    if ext.has_data and isfinite(span_x) and isfinite(span_y) and span_x > 10.0 and span_y > 10.0:
        v_pass.append(f"图幅有效包络尺寸合理 ({span_x:.1f} × {span_y:.1f} mm)")
    else:
        v_score -= 10.0
        v_ded.append("图纸有效几何包络为空或过小 (-10)")

    if audit_data is not None:
        issues = audit_data.get("issues", [])
        ortho_or_layout_errs = [
            i for i in issues if i.get("severity") == "error" and i.get("category") in {"layout", "semantic"}
        ]
        if not ortho_or_layout_errs:
            v_pass.append("多视图正交投影（长对正/高平齐/宽相等）与保护区校验零误差")
        else:
            loss = min(10.0, 5.0 * len(ortho_or_layout_errs))
            v_score -= loss
            v_ded.append(f"存在 {len(ortho_or_layout_errs)} 项视图投影或布局越界错误 (-{loss:g})")
    else:
        recommendations.append("未找到与本图摘要相符的布局审计，需独立检查视图及图框。")

    dim_views = RubricDimensionScore(
        "layout_and_views",
        "图幅构图与正交投影一致性",
        round(max(0.0, v_score), 1),
        20.0,
        tuple(v_pass),
        tuple(v_ded),
    )

    # ------------------------------------------------------------------
    # 4. Engineering Dimension Chain & Collision-Free Readability (20 pts)
    # ------------------------------------------------------------------
    d_score = 20.0
    d_pass: list[str] = []
    d_ded: list[str] = []

    dim_entities = [e for e in entities if e.dxftype() == "DIMENSION"]
    text_entities = [e for e in entities if e.dxftype() in {"TEXT", "MTEXT"}]
    all_text_strings = [
        (str(e.dxf.get("text", "")) if e.dxftype() == "TEXT" else e.plain_text()).strip()
        for e in text_entities
    ]
    eng_callouts = [t for t in all_text_strings if any(tok in t for tok in ("⌀", "Φ", "R", "kV", "mm", "AC-", "C"))]

    if len(dim_entities) >= 3:
        d_pass.append(f"包含 {len(dim_entities)} 个原生关联工程尺寸标注 (DIMENSION)")
    elif len(dim_entities) >= 1 or len(eng_callouts) >= 4:
        d_pass.append(f"包含工程尺寸与参数标注 ({len(dim_entities)} 个尺寸图元, {len(eng_callouts)} 条技术标注)")
    else:
        d_score -= 10.0
        d_ded.append("图纸缺少尺寸标注图元 (-10)")
        recommendations.append("补充定形尺寸、定位尺寸与总体包络尺寸链。")

    if audit_data is not None:
        coll_errs = [i for i in audit_data.get("issues", []) if i.get("code") == "LAYOUT_COLLISION"]
        if not coll_errs:
            d_pass.append("标注文字与图框/表格网格防压线碰撞校验 100% 通过")
        else:
            loss = min(8.0, 4.0 * len(coll_errs))
            d_score -= loss
            d_ded.append(f"存在 {len(coll_errs)} 处标注或文字压线碰撞 (-{loss:g})")
    else:
        recommendations.append("尺寸可读性须以当前图纸的碰撞复核结果为准。")

    dim_annots = RubricDimensionScore(
        "dimensions_and_annotations",
        "尺寸链与防压线可读性",
        round(max(0.0, d_score), 1),
        20.0,
        tuple(d_pass),
        tuple(d_ded),
    )

    # ------------------------------------------------------------------
    # 5. Title Block, Frame & Font Coverage (15 pts)
    # ------------------------------------------------------------------
    t_score = 15.0
    t_pass: list[str] = []
    t_ded: list[str] = []

    joined_upper = " ".join(all_text_strings).upper()
    has_title_meta = (
        any(k in joined_upper for k in ("图号", "比例", "图名", "DWG", "SCALE", "TITLE"))
        or "FRAME" in used_layers
        or "TITLE" in used_layers
        or "BORDER" in used_layers
    )
    if has_title_meta:
        t_pass.append("具备标准工程图框与标题栏元数据")
    else:
        t_score -= 9.0
        t_ded.append("未检测到标准内图框或标题栏字段 (-9)")
        recommendations.append("在图纸右下角添加符合 GB/T 10609.1 的标准分格标题栏。")

    style_names = {s.dxf.name.upper() for s in doc.styles}
    if len(style_names - {"STANDARD"}) >= 1:
        t_pass.append("配置了独立工程字体样式，支持中英文与工程符号")
    else:
        t_score -= 3.0
        t_ded.append("仅使用默认 Standard 字体样式 (-3)")

    dim_title = RubricDimensionScore(
        "title_block_and_fonts",
        "图框标题栏与字体规范度",
        round(max(0.0, t_score), 1),
        15.0,
        tuple(t_pass),
        tuple(t_ded),
    )

    dimensions_tuple = (dim_geom, dim_layers, dim_views, dim_annots, dim_title)
    builtin_total = round(sum(d.score for d in dimensions_tuple), 1)

    # ------------------------------------------------------------------
    # Optional cad-1000-hours style custom rubrics.json evaluation
    # ------------------------------------------------------------------
    custom_results: list[CustomCriterionResult] = []
    if custom_rubric is not None:
        raw_items = (
            custom_rubric.get("criteria", custom_rubric.get("rubrics", []))
            if isinstance(custom_rubric, Mapping)
            else custom_rubric
        )
        for idx, item in enumerate(raw_items, start=1):
            cid = str(item.get("id", f"R-{idx:02d}"))
            desc = str(item.get("description", item.get("title", cid)))
            weight = float(item.get("weight", 10.0))
            status_str, detail = _evaluate_single_custom_criterion(
                item,
                entities=entities,
                used_layers=used_layers,
                dim_count=len(dim_entities),
                all_texts=all_text_strings,
                spans=(span_x, span_y),
                audit_error_count=len(ez_auditor.errors),
            )
            ok = status_str == "passed"
            custom_results.append(
                CustomCriterionResult(
                    criterion_id=cid,
                    description=desc,
                    weight=weight,
                    earned=weight if ok else 0.0,
                    passed=ok,
                    detail=detail,
                    status=status_str,
                )
            )
            if status_str == "unevaluated":
                recommendations.append(f"专项评分项 [{cid}] 未评估（计 0 分）：{detail}")
            elif not ok:
                recommendations.append(f"未满足专项评分项 [{cid}]：{desc}（{detail}）")

    if custom_results:
        total_w = sum(c.weight for c in custom_results) or 1.0
        custom_pct = (sum(c.earned for c in custom_results) / total_w) * 100.0
        # Blend 50% universal engineering hygiene + 50% task-specific rubric criteria
        final_score = round(0.5 * builtin_total + 0.5 * custom_pct, 1)
    else:
        final_score = builtin_total

    if not native_editability["passed"]:
        final_score = min(final_score, 59.0)
        recommendations.append("原生图元验收失败：移除参考底图并重建可编辑几何。")
    from .sheet_review import inspect_sheet
    independent = inspect_sheet(doc, {}, formal=True, name=path.name, controlled=False)
    defects = [one for one in independent["issues"] if one["severity"] == "error"]
    if defects:
        final_score = min(final_score, 59.0)
        recommendations.extend(dict.fromkeys(i["message"] for i in defects))
    if sha256_file(path) != digest:
        raise ValueError("图纸在评分过程中已变化")
    grade, grade_zh = _grade_for_score(final_score)
    return RubricScoreReport(
        total_score=final_score,
        max_score=100.0,
        grade=grade,
        grade_label_zh=grade_zh,
        entity_count=len(entities),
        dimensions=dimensions_tuple,
        custom_criteria=tuple(custom_results),
        recommendations=tuple(recommendations),
        native_editability=native_editability,
    )


def _raw_label_numbers(raw_lbl: str) -> list[float]:
    cleaned = re.sub(r"%%[cpd]", "Ø", raw_lbl.strip(), flags=re.IGNORECASE)
    base_part = re.split(r"±|\(", cleaned, maxsplit=1)[0].strip()
    base_part = re.sub(r"^\d+\s*[×xX*-]\s*(?=[⌀∅ØøΦφФфRrMm\d])", "", base_part)
    vals: list[float] = []
    for tok in re.findall(r"(?<![A-Za-z0-9.])\d+(?:\.\d+)?(?![0-9])", base_part):
        try:
            vals.append(float(tok))
        except ValueError:
            pass
    return vals


def _effective_dim_measurement(ent: Any) -> float | None:
    try:
        meas = float(ent.get_measurement())
    except Exception:
        return None
    if not isfinite(meas) or meas < 0.0:
        return None
    lfac = 1.0
    try:
        override_d = ent.override()
        ov_lfac = (
            override_d.dimstyle_attribs.get("dimlfac")
            if hasattr(override_d, "dimstyle_attribs")
            else override_d.get("dimlfac")
        )
        if ov_lfac is not None and float(ov_lfac) != 0.0:
            lfac = abs(float(ov_lfac))
        elif ent.doc is not None:
            ds_name = str(ent.dxf.get("dimstyle", "Standard"))
            if ds_name in ent.doc.dimstyles:
                ds_lfac = float(ent.doc.dimstyles.get(ds_name).dxf.get("dimlfac", 1.0) or 1.0)
                if ds_lfac > 0.0:
                    lfac = abs(ds_lfac)
    except Exception:
        pass
    return meas * lfac


def _infer_verified_sheet_scales(entities: list[object], all_texts: list[str]) -> tuple[float, ...]:
    """Infer uniform title-block drawing scale factors `denom/numer` ONLY when backed by sheet-wide dimensions."""
    joined = "\n".join(all_texts)
    cand_factors: set[float] = set()
    for m_sc in re.finditer(r"\b(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)\b", joined):
        num_s, den_s = float(m_sc.group(1)), float(m_sc.group(2))
        if num_s > 0.0 and den_s > 0.0 and not isclose(num_s, den_s, rel_tol=1e-6):
            ratio = den_s / num_s
            if 0.05 <= ratio <= 500.0:
                cand_factors.add(round(ratio, 6))
    if not cand_factors:
        return (1.0,)

    dim_pairs: list[tuple[float, list[float]]] = []
    for ent in entities:
        if getattr(ent, "dxftype", lambda: "")() != "DIMENSION":
            continue
        meas = _effective_dim_measurement(ent)
        raw_lbl = str(ent.dxf.get("text", "")).strip()
        if meas is not None and meas > 1e-6 and raw_lbl and raw_lbl != "<>":
            lbl_nums = _raw_label_numbers(raw_lbl)
            if lbl_nums:
                dim_pairs.append((meas, lbl_nums))

    verified = [1.0]
    if len(dim_pairs) >= 2:
        for fac in sorted(cand_factors):
            hits = sum(
                1
                for meas, lbl_nums in dim_pairs
                if any(abs(v - meas * fac) <= max(0.5, 0.025 * meas * fac) for v in lbl_nums)
            )
            if hits >= max(2, int(0.75 * len(dim_pairs))):
                verified.append(fac)
    return tuple(verified)


def _extract_nominal_dimension_numbers(
    ent: Any,
    *,
    allowed_scale_factors: tuple[float, ...] = (1.0,),
) -> list[float]:
    """Extract nominal dimension value(s) from a DXF DIMENSION while rejecting forged text overrides."""
    meas = _effective_dim_measurement(ent)
    raw_lbl = str(ent.dxf.get("text", "")).strip()
    if raw_lbl and raw_lbl != "<>":
        lbl_vals = _raw_label_numbers(raw_lbl)
        if meas is not None:
            if meas <= 1e-6:
                return []
            verified_vals = [
                val
                for val in lbl_vals
                if any(
                    abs(val - meas * sc) <= max(0.5, 0.025 * meas * sc)
                    or (
                        # Diameter label on radius measurement (or vice versa) when drawn legitimately
                        int(ent.dxf.get("dimtype", 0)) & 7 in {3, 4}
                        and abs(val - 2.0 * meas * sc) <= max(0.5, 0.025 * 2.0 * meas * sc)
                    )
                    for sc in allowed_scale_factors
                )
            ]
            if verified_vals:
                return verified_vals
            # Text override conflicts with true geometric `ent.get_measurement()`: reject forged label and return true meas!
            return [meas]
        if lbl_vals:
            return lbl_vals

    if meas is not None and meas > 1e-6:
        return [meas]
    return []


def _evaluate_single_custom_criterion(
    rule: Mapping[str, Any],
    *,
    entities: list[object],
    used_layers: set[str],
    dim_count: int,
    all_texts: list[str],
    spans: tuple[float, float],
    audit_error_count: int,
) -> tuple[str, str]:
    raw_type = rule.get("type")
    check_type = str(raw_type).strip().lower() if raw_type is not None else ""
    joined_text = "\n".join(all_texts)

    if check_type == "zero_audit_errors":
        return ("passed" if audit_error_count == 0 else "failed", f"ezdxf errors={audit_error_count}")

    if check_type == "required_layers" or (not check_type and "required_layers" in rule):
        req = {str(x).upper() for x in rule.get("required_layers", [])}
        missing = sorted(req - used_layers)
        return ("passed" if not missing else "failed", "全部具备" if not missing else f"缺少图层 {missing}")

    if check_type == "min_dimensions" or (not check_type and "min_dimensions" in rule):
        target = int(rule.get("min_dimensions", 1))
        return ("passed" if dim_count >= target else "failed", f"实际标注数 {dim_count} / 要求 >= {target}")

    if check_type == "min_entities" or (not check_type and "min_entities" in rule):
        target = int(rule.get("min_entities", 1))
        return ("passed" if len(entities) >= target else "failed", f"实际图元数 {len(entities)} / 要求 >= {target}")

    if check_type == "required_texts" or (not check_type and "required_texts" in rule):
        req_t = [str(x) for x in rule.get("required_texts", [])]
        miss_t = [t for t in req_t if t.casefold() not in joined_text.casefold()]
        return ("passed" if not miss_t else "failed", "全部命中" if not miss_t else f"缺少文本 {miss_t}")

    if check_type == "expected_dimension_values" or (not check_type and "expected_dimension_values" in rule):
        expected_vals = [float(x) for x in rule.get("expected_dimension_values", [])]
        tol = float(rule.get("tolerance", 0.05))
        if tol < 0.0:
            return ("unevaluated", f"expected_dimension_values 规则容差不能为负数: {tol}")
        verified_scales = _infer_verified_sheet_scales(entities, all_texts)
        dim_values: list[float] = []
        for ent in entities:
            if ent.dxftype() == "DIMENSION":
                dim_values.extend(_extract_nominal_dimension_numbers(ent, allowed_scale_factors=verified_scales))
        unmatched: list[float] = []
        for ev in expected_vals:
            if not any(abs(dv - ev) <= tol + 1e-9 for dv in dim_values):
                unmatched.append(ev)
        return ("passed" if not unmatched else "failed", "关键尺寸全部匹配" if not unmatched else f"未检出尺寸标注 {unmatched}")

    if check_type in {"entity_count", "expected_circle_count"} or (
        not check_type and any(k in rule for k in ("expected_count", "expected_circle_count"))
    ):
        target_dxf = str(rule.get("dxftype", "CIRCLE" if "expected_circle_count" in rule else "")).strip().upper()
        target_layer = str(rule.get("layer", "")).strip().upper()
        tol = float(rule.get("tolerance", 0.1))
        dia_req = rule.get("diameter")
        rad_min = rule.get("radius_min")
        rad_max = rule.get("radius_max")
        matched_cnt = 0
        for ent in entities:
            dt = ent.dxftype()
            if target_dxf and dt != target_dxf:
                continue
            if target_layer and str(ent.dxf.get("layer", "0") or "0").upper() != target_layer:
                continue
            if dt == "CIRCLE":
                r_val = float(ent.dxf.get("radius", 0.0))
                if dia_req is not None and abs(2.0 * r_val - float(dia_req)) > tol + 1e-9:
                    continue
                if rad_min is not None and r_val < float(rad_min) - 1e-9:
                    continue
                if rad_max is not None and r_val > float(rad_max) + 1e-9:
                    continue
            matched_cnt += 1
        exp_cnt = rule.get("expected_count", rule.get("expected_circle_count"))
        min_cnt = rule.get("min_count")
        max_cnt = rule.get("max_count")
        ok = True
        if exp_cnt is not None and matched_cnt != int(exp_cnt):
            ok = False
        if min_cnt is not None and matched_cnt < int(min_cnt):
            ok = False
        if max_cnt is not None and matched_cnt > int(max_cnt):
            ok = False
        return (
            "passed" if ok else "failed",
            f"实测匹配图元数 {matched_cnt}" + (f"（期望 {int(exp_cnt)}）" if exp_cnt is not None else ""),
        )

    if check_type == "bbox_min_span" or (not check_type and "bbox_min_span" in rule):
        min_w, min_h = rule.get("bbox_min_span", [10.0, 10.0])
        ok = spans[0] >= float(min_w) and spans[1] >= float(min_h)
        return ("passed" if ok else "failed", f"实际包络 {spans[0]:.1f}×{spans[1]:.1f} mm")

    if check_type == "bbox_span" or (
        not check_type
        and any(k in rule for k in ("bbox_span", "expected_width", "expected_height", "width", "height"))
    ):
        tol = float(rule.get("tolerance", 1.0))
        if tol < 0.0:
            return ("unevaluated", f"bbox_span 规则容差不能为负数: {tol}")
        raw_span = rule.get("bbox_span")
        if isinstance(raw_span, (list, tuple)) and len(raw_span) >= 2:
            exp_w, exp_h = float(raw_span[0]), float(raw_span[1])
            ok = abs(spans[0] - exp_w) <= tol + 1e-9 and abs(spans[1] - exp_h) <= tol + 1e-9
            return (
                "passed" if ok else "failed",
                f"实际包络 {spans[0]:.2f}×{spans[1]:.2f} mm（期望 {exp_w:g}×{exp_h:g} ± {tol:g} mm）",
            )
        exp_w_opt = rule.get(
            "width",
            rule.get(
                "expected_width",
                raw_span if isinstance(raw_span, (int, float)) else rule.get("value"),
            ),
        )
        exp_h_opt = rule.get("height", rule.get("expected_height"))
        if exp_w_opt is None and exp_h_opt is None:
            return ("unevaluated", "bbox_span 规则缺少 width/expected_width/height 目标值")
        ok_w = True if exp_w_opt is None else abs(spans[0] - float(exp_w_opt)) <= tol + 1e-9
        ok_h = True if exp_h_opt is None else abs(spans[1] - float(exp_h_opt)) <= tol + 1e-9
        return (
            "passed" if (ok_w and ok_h) else "failed",
            f"实际包络 {spans[0]:.2f}×{spans[1]:.2f} mm（容差 ±{tol:g} mm）",
        )

    return ("unevaluated", f"未实现的评分规则类型: {check_type or sorted(rule.keys())!r}")
