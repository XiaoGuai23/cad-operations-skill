"""Conversational natural-language region revision compiler & atomic executor.

Powers the blue-dashed marquee box + floating capsule workflow ("指哪改哪"):
1. Binds strictly to the source DXF's SHA-256 fingerprint;
2. Resolves entities inside the marquee `region_box` and/or `candidate_handles`;
3. Strips negated preservation clauses ("不要删除这个孔，把直径改为 18"), converts
   explicit prompt units to DXF `$INSUNITS`, dispatches by geometric property first,
   synchronizes only geometrically associated dimensions, and enforces
   `compare_untouched` so out-of-scope entities can never be mutated silently.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from copy import deepcopy
import inspect
from math import atan2, cos, degrees, hypot, isclose, isfinite, pi, radians, sin
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any

import ezdxf
from ezdxf import bbox
from ezdxf.math import Matrix44

from cad_skill_core.dxf_safety import read_dxf_private

from .common import RevisionError, compare_untouched, save_revision_candidate, sha256_file, snapshot_modelspace
from .edits import _DELETE
from .intent_compiler import (
    IntentOp,
    UnitContext,
    compile_nl_intent,
    derive_post_checks_from_ast,
    gate_prompt_modality,
    unwrap_quoted_numbers,
)
from .ir_engine import (
    _publish_new_revision,
    _render_dimension_with_arrow_fallback,
    _sanitize_dangling_dimstyle_arrows,
    _split_feature_clauses,
    _verify_staged_scope,
    compile_nl_to_feature_ir,
    execute_revision_ir,
)
from .post_verify import (
    CircleDiameterEqualsCheck,
    DimensionMeasurementCheck,
    HandlesAbsentCheck,
    HandlesTranslatedCheck,
    LeaderSideMatchesCheck,
    LinearSpanEqualsCheck,
    NoDuplicatePcdDimensionCheck,
    OutsideRegionGeometryPreservedCheck,
    PitchCircleGeometryPreservedCheck,
    PostConditionSpec,
    ResizedCircleDimensionsSyncedCheck,
    TextContainsCheck,
    _cluster_outline_x_centers,
    _dim_spans_pitch_geometry,
    _entity_anchor_xy,
    _extract_standalone_dim_nominal,
    detect_bolt_circle_summary_mm,
    resolve_document_dimlfac,
    resolve_effective_dimlfac,
    verify_revision_post_conditions,
)

_MAX_BLOCK_NESTING_DEPTH = 256
from .transaction import DocumentCheckpoint
from .workflow import apply_revision, inventory_drawing

_DOC_UNIT_MM: dict[int, float] = {
    1: 25.4,    # Inches
    2: 304.8,   # Feet
    4: 1.0,     # Millimetres
    5: 10.0,    # Centimetres
    6: 1000.0,  # Metres
}
_DOC_UNIT_LABEL: dict[int, str] = {
    0: "",
    1: "in",
    2: "ft",
    4: "mm",
    5: "cm",
    6: "m",
}
_PROMPT_UNIT_MM: tuple[tuple[re.Pattern[str], float], ...] = (
    (re.compile(r"^(?:mm|millimet(?:er|re)s?|毫米)$", re.IGNORECASE), 1.0),
    (re.compile(r"^(?:cm|centimet(?:er|re)s?|厘米|公分)$", re.IGNORECASE), 10.0),
    (re.compile(r"^(?:in|inch(?:es)?|英寸|\")$", re.IGNORECASE), 25.4),
    (re.compile(r"^(?:ft|feet|foot|英尺|')$", re.IGNORECASE), 304.8),
    (re.compile(r"^(?:m|met(?:er|re)s?|米)$", re.IGNORECASE), 1000.0),
)
_UNIT_TOKEN_PATTERN = r"(?:millimet(?:er|re)s?|centimet(?:er|re)s?|inch(?:es)?|feet|foot|met(?:er|re)s?|毫米|厘米|公分|英寸|英尺|mm|cm|in|ft|m|\")"

_NEGATED_CLAUSE_RE = re.compile(
    r"^\s*(?:请)?(?:千万|一定|切记|注意)?\s*"
    r"(?:不要|不用|不必|别|勿|切勿|不准|不能|无需|禁止|不(?:要|去|可)?|保留|保持|维持|"
    r"do\s*not\b|don'?t\b|never\b|without\b|keep\b|preserve\b)",
    re.IGNORECASE,
)
_INLINE_NEGATED_ACTION_RE = re.compile(
    r"(?:不要|不用|不必|别|勿|切勿|不准|不能|无需|禁止|不|do\s*not|don'?t|never|without)\s*"
    r"(?:去|把[^\s，,；;。]{0,10})?\s*(?:删除?|删掉|去掉|移除|清除|改动?|变动?|delete|remove)",
    re.IGNORECASE,
)
_DELETE_VERB_RE = re.compile(r"(?:删除|删掉|删去|删|去掉|移除|清除|\bdelete\b|\bremove\b)", re.IGNORECASE)
_LINEAR_PROP_RE = re.compile(
    r"(?:线长|长度|边长|总长|总宽|总高|底板长|底板宽|板宽|板高|宽度|高度|跨度|"
    r"\blength\b|\bwidth\b|\bheight\b|\bspan\b|"
    r"(?:(?<!半)(?<!直)(?<!孔)(?<!外)(?<!内)长|宽|高)\s*(?:度)?\s*(?:改成|改为|设为|调整为|变成|=|:|：|\d))",
    re.IGNORECASE,
)
_CIRCLE_PROP_RE = re.compile(
    r"(?:孔径|直径|半径|外径|内径|螺栓孔|安装孔|通孔|圆孔|圆弧|孔|圆|"
    r"\bdiameter\b|\bradius\b|\bhole\b|\bcircle\b|"
    r"[⌀∅ØøΦφФф]\s*\d|(?<![A-Za-z])R\s*\d)",
    re.IGNORECASE,
)
_NUM_WITH_UNIT_RE = re.compile(
    rf"[⌀∅ØøΦφФфRr]?\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{_UNIT_TOKEN_PATTERN})?(?![A-Za-z])",
    re.IGNORECASE,
)
_POST_VERB_NUM_WITH_UNIT_RE = re.compile(
    rf"(?:改到|改为|改成|扩到|扩大到|缩到|缩小到|设为|设置?为|调整为|变成|=|->|→|=>|\bto\b)\s*[⌀∅ØøΦφФфRr]?\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{_UNIT_TOKEN_PATTERN})?(?![A-Za-z])",
    re.IGNORECASE,
)
_DIAM_SYMBOL_NUM_WITH_UNIT_RE = re.compile(
    rf"[⌀∅ØøΦφФф]\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{_UNIT_TOKEN_PATTERN})?(?![A-Za-z])",
    re.IGNORECASE,
)
_SCOPE_META_CLAUSE_RE = re.compile(
    r"^\s*(?:以后|今后|后续|默认|记住|统一|本项目|这个项目)[^，,。；;\n]*?(?:点一个|只改一个|整组|同组|保留.*小数|合并标注|分开标)",
    re.IGNORECASE,
)


def _insert_array_counts(ent: Any) -> tuple[int, int]:
    """Return `(row_count, column_count)` for an INSERT entity (both >= 1)."""
    if ent.dxftype() != "INSERT":
        return (1, 1)
    rows = max(1, int(ent.dxf.get("row_count", 1) or 1))
    cols = max(1, int(ent.dxf.get("column_count", 1) or 1))
    return (rows, cols)


def _is_array_insert(ent: Any) -> bool:
    rows, cols = _insert_array_counts(ent)
    return (rows * cols) > 1


def _iter_insert_cells(ent: Any) -> list[Any]:
    """Expand an array INSERT (MINSERT) into per-cell virtual INSERTs; return `[ent]` otherwise."""
    if _is_array_insert(ent):
        try:
            cells = list(ent.multi_insert())
            if cells:
                return cells
        except Exception:
            pass
    return [ent]


def _circle_wcs_center_2d(ent: Any) -> tuple[float, float]:
    """Return a CIRCLE/ARC center in WCS (x, y), honoring OCS extrusion (e.g. `(0, 0, -1)`)."""
    c = ent.dxf.center
    try:
        ext = ent.dxf.get("extrusion", (0.0, 0.0, 1.0))
        ex, ey, ez = float(ext.x), float(ext.y), float(ext.z)
        if abs(ex) <= 1e-6 and abs(ey) <= 1e-6 and ez > 0.0:
            return float(c.x), float(c.y)
        wc = ent.ocs().to_wcs(c)
        return float(wc.x), float(wc.y)
    except Exception:
        return float(c.x), float(c.y)


def _circle_within_box(
    ent: Any,
    box: tuple[float, float, float, float],
    *,
    tol: float = 1e-3,
    center_only: bool = False,
) -> bool:
    bx0, by0, bx1, by1 = (
        min(box[0], box[2]),
        min(box[1], box[3]),
        max(box[0], box[2]),
        max(box[1], box[3]),
    )
    cx, cy = _circle_wcs_center_2d(ent)
    if center_only:
        return (bx0 - tol <= cx <= bx1 + tol) and (by0 - tol <= cy <= by1 + tol)
    r = float(ent.dxf.radius)
    return (cx - r >= bx0 - tol) and (cx + r <= bx1 + tol) and (cy - r >= by0 - tol) and (cy + r <= by1 + tol)


def _entity_within_box(
    ent: Any,
    box: tuple[float, float, float, float],
    *,
    tol: float = 1e-3,
    _depth: int = 0,
    _visited_blocks: frozenset[str] = frozenset(),
) -> bool:
    """Return True iff the entity's entire bounding box lies within `box` (Window Selection).

    For array INSERTs (MINSERT) or nested INSERT assemblies, returns True if at least one individual
    array cell or nested INSERT lies completely within `box`.
    """
    bx0, by0, bx1, by1 = (
        min(box[0], box[2]),
        min(box[1], box[3]),
        max(box[0], box[2]),
        max(box[1], box[3]),
    )
    if _is_array_insert(ent):
        for cell in _iter_insert_cells(ent):
            if _entity_within_box(cell, box, tol=tol, _depth=_depth + 1, _visited_blocks=_visited_blocks):
                return True
        return False
    try:
        ext = bbox.extents([ent])
    except Exception:
        return False
    if ext.has_data and (
        float(ext.extmin.x) >= bx0 - tol
        and float(ext.extmax.x) <= bx1 + tol
        and float(ext.extmin.y) >= by0 - tol
        and float(ext.extmax.y) <= by1 + tol
    ):
        return True
    if ent.dxftype() == "INSERT" and _depth < 16:
        b_cf = str(ent.dxf.get("name", "") or "").strip().casefold()
        if b_cf and b_cf in _visited_blocks:
            return False
        next_vis = (_visited_blocks | {b_cf}) if b_cf else _visited_blocks
        try:
            v_ents = list(ent.virtual_entities())
        except Exception:
            v_ents = []
        for ve in v_ents:
            if ve.dxftype() == "INSERT" and _entity_within_box(
                ve, box, tol=tol, _depth=_depth + 1, _visited_blocks=next_vis
            ):
                return True
    return False


def _iter_virtual_circles_recursive(
    ent_obj: Any,
    depth: int = 0,
    max_depth: int | None = None,
    *,
    doc: Any | None = None,
    visited_blocks: frozenset[str] = frozenset(),
) -> list[Any]:
    eff_max = _MAX_BLOCK_NESTING_DEPTH if max_depth is None else max_depth
    if depth >= eff_max:
        return []
    doc_obj = doc if doc is not None else getattr(ent_obj, "doc", None)
    bname = str(ent_obj.dxf.get("name", "") or "")
    bname_cf = bname.strip().casefold()
    if bname_cf and bname_cf in visited_blocks:
        return []
    next_visited = (visited_blocks | {bname_cf}) if bname_cf else visited_blocks
    blk_def = None
    if doc_obj is not None and bname:
        canon = next((str(b.name) for b in doc_obj.blocks if str(b.name).casefold() == bname_cf), None)
        if canon is not None:
            blk_def = doc_obj.blocks.get(canon)
    found: list[Any] = []
    for cell_obj in _iter_insert_cells(ent_obj):
        sx = abs(float(cell_obj.dxf.get("xscale", 1.0) or 1.0))
        sy = abs(float(cell_obj.dxf.get("yscale", 1.0) or 1.0))
        has_nested_arr = bool(
            blk_def is not None
            and not getattr(blk_def, "is_xref", False)
            and any(_is_array_insert(be) for be in blk_def if be.dxftype() == "INSERT")
        )
        v_iter: list[Any] = []
        if has_nested_arr and blk_def is not None and (not isclose(sx, 1.0, abs_tol=1e-4) or not isclose(sy, 1.0, abs_tol=1e-4)):
            m44 = cell_obj.matrix44()
            for be in blk_def:
                if not be.is_alive:
                    continue
                for sub_c in (_iter_insert_cells(be) if be.dxftype() == "INSERT" else [be]):
                    cp = sub_c.copy()
                    cp.transform(m44)
                    v_iter.append(cp)
        else:
            try:
                v_iter = list(cell_obj.virtual_entities())
            except Exception:
                continue
        for ve in v_iter:
            vt = ve.dxftype()
            if vt == "CIRCLE" and str(ve.dxf.get("layer", "")).upper() != "CENTER":
                found.append(ve)
            elif vt == "INSERT":
                found.extend(
                    _iter_virtual_circles_recursive(
                        ve,
                        depth + 1,
                        eff_max,
                        doc=doc_obj,
                        visited_blocks=next_visited,
                    )
                )
    return found


def _partition_array_cells(
    ins_ent: Any,
    box: tuple[float, float, float, float] | None,
) -> tuple[list[Any], list[Any]]:
    """Split an array INSERT's cells into `(matched_cells, preserved_cells)` relative to `box`."""
    cells = _iter_insert_cells(ins_ent)
    if box is None:
        return cells, []
    matched: list[Any] = []
    preserved: list[Any] = []
    for cell in cells:
        if _entity_within_box(cell, box):
            matched.append(cell)
        else:
            preserved.append(cell)
    if matched:
        return matched, preserved
    # Fallback: marquee might enclose a hole inside a larger block cell rather than the whole cell.
    matched = []
    preserved = []
    for cell in cells:
        vcs = _iter_virtual_circles_recursive(cell)
        if any(_circle_within_box(vc, box) for vc in vcs):
            matched.append(cell)
        else:
            preserved.append(cell)
    if matched:
        return matched, preserved
    matched = []
    preserved = []
    for cell in cells:
        vcs = _iter_virtual_circles_recursive(cell)
        if any(_circle_within_box(vc, box, center_only=True) for vc in vcs):
            matched.append(cell)
        else:
            preserved.append(cell)
    return matched, preserved


def _materialize_insert_cell(msp_obj: Any, src_ins: Any, cell_ins: Any) -> Any:
    attribs: dict[str, Any] = {
        "layer": str(cell_ins.dxf.get("layer", src_ins.dxf.get("layer", "0")) or "0"),
        "xscale": float(cell_ins.dxf.get("xscale", 1.0)),
        "yscale": float(cell_ins.dxf.get("yscale", 1.0)),
        "zscale": float(cell_ins.dxf.get("zscale", 1.0)),
        "rotation": float(cell_ins.dxf.get("rotation", 0.0)),
        "row_count": 1,
        "column_count": 1,
        "row_spacing": 0.0,
        "column_spacing": 0.0,
    }
    for opt_attr in ("extrusion", "color", "true_color", "linetype", "lineweight", "ltscale", "invisible"):
        if src_ins.dxf.hasattr(opt_attr):
            attribs[opt_attr] = src_ins.dxf.get(opt_attr)
    return msp_obj.add_blockref(str(cell_ins.dxf.name), cell_ins.dxf.insert, dxfattribs=attribs)


def _count_leaf_occurrences_in_insert(
    ins_obj: Any,
    target_cf: str,
    box: tuple[float, float, float, float] | None,
    depth: int = 0,
) -> tuple[int, int]:
    """Return `(total_leaf_occurrences, matched_in_box_occurrences)` of `target_cf` inside `ins_obj`."""
    if depth >= _MAX_BLOCK_NESTING_DEPTH:
        return 0, 0
    total_cnt = 0
    matched_cnt = 0
    for cell in _iter_insert_cells(ins_obj):
        cname = str(cell.dxf.get("name", "") or "").casefold()
        if cname == target_cf:
            total_cnt += 1
            if box is None:
                matched_cnt += 1
            elif _entity_within_box(cell, box):
                matched_cnt += 1
            else:
                vcs = _iter_virtual_circles_recursive(cell)
                if any(_circle_within_box(vc, box) for vc in vcs) or any(
                    _circle_within_box(vc, box, center_only=True) for vc in vcs
                ):
                    matched_cnt += 1
            continue
        try:
            v_ents = list(cell.virtual_entities())
        except Exception:
            continue
        for ve in v_ents:
            if ve.dxftype() == "INSERT":
                sub_tot, sub_mat = _count_leaf_occurrences_in_insert(ve, target_cf, box, depth + 1)
                total_cnt += sub_tot
                matched_cnt += sub_mat
    return total_cnt, matched_cnt


def _extract_affirmative_prompt(prompt: str) -> tuple[str, bool]:
    """Strip negated / conditional / advisory clauses via unified `IntentCompiler` gate."""
    affirmative, rejected = gate_prompt_modality(prompt)
    return affirmative, len(rejected) > 0


def _is_question_only(
    prompt: str,
    *,
    has_structured_ir: bool = False,
    has_approved_diameter: bool = False,
) -> bool:
    if has_structured_ir or has_approved_diameter:
        return False
    txt = prompt.strip()
    if not txt:
        return True
    if txt.endswith("?") or txt.endswith("？"):
        return True
    edit_verbs = (
        "删", "去掉", "移除", "清除", "改", "变", "设为", "设置", "调整", "放大", "缩小", "扩", "缩", "换", "更新",
        "移", "偏", "替换", "新增", "添加", "增加", "新开", "开", "钻", "打", "加一", "倒角", "倒圆",
        "圆角", "导圆", "倒斜角", "斜角", "镜像", "对称复制", "旋转", "翻转", "缩放", "修剪", "延伸",
        "合并", "合标", "分开标", "单独标", "另标", "拆开", "放左", "放右", "左置", "右置", "放",
        "delete", "delet", "remove", "remov", "change", "chang", "modify", "modif", "set", "resize", "resiz",
        "enlarge", "enlarg", "move", "mov", "shift", "merge", "combine", "split",
        "add", "chamfer", "fillet", "mirror", "rotate", "scale", "trim", "extend",
    )
    return not any(v in txt.lower() for v in edit_verbs)


def _convert_length_to_doc_units(
    raw_val: float,
    raw_unit: str | None,
    doc_units: int,
) -> tuple[float, str]:
    """Convert an explicit prompt length value into the DXF document's `$INSUNITS`."""
    unit_lbl = _DOC_UNIT_LABEL.get(doc_units, f"unit({doc_units})")
    if not raw_unit or not raw_unit.strip():
        return raw_val, unit_lbl
    u_tok = raw_unit.strip()
    prompt_mm: float | None = None
    for pat, factor_mm in _PROMPT_UNIT_MM:
        if pat.fullmatch(u_tok):
            prompt_mm = factor_mm
            break
    if prompt_mm is None:
        return raw_val, unit_lbl
    if doc_units == 0:
        raise RevisionError(
            "当前 DXF 未声明物理单位 ($INSUNITS=0)，拒绝隐式跨单位换算；请去掉单位后缀直接按图纸单位输入或先声明图纸单位。"
        )
    doc_mm = _DOC_UNIT_MM.get(doc_units)
    if doc_mm is None:
        raise RevisionError(f"不支持将「{raw_unit}」自动换算至当前 DXF 单位代码 ($INSUNITS={doc_units})。")
    return raw_val * (prompt_mm / doc_mm), unit_lbl


def _extract_dim_nominal_values(ent: Any, *, dim_lfac: float = 1.0) -> list[float]:
    vals: list[float] = []
    txt = str(ent.dxf.get("text", "")).strip()
    if txt and txt != "<>":
        base = re.split(r"±|\(", txt, maxsplit=1)[0].strip()
        base = re.sub(r"^\d+\s*[×xX*-]\s*(?=[⌀∅ØøΦφФфRrMm\d])", "", base)
        for tok in re.findall(r"(?<![A-Za-z0-9.])\d+(?:\.\d+)?(?![0-9.])", base):
            try:
                vals.append(float(tok))
            except ValueError:
                pass
    try:
        meas = float(ent.get_measurement()) * dim_lfac
        if isfinite(meas) and meas > 0:
            vals.append(meas)
    except Exception:
        pass
    return vals


def _match_associated_circle_dimension(
    dim_ent: Any,
    target_Geom: Sequence[tuple[float, float, float]],
    old_diam: float,
    old_radius: float,
    *,
    dim_lfac: float = 1.0,
) -> tuple[bool, bool, tuple[float, float] | None]:
    """Return `(is_associated, is_radial_dim, matched_center)` for a DIMENSION entity."""
    dtype = int(dim_ent.dxf.get("dimtype", 0)) & 7
    txt = str(dim_ent.dxf.get("text", "")).strip()
    is_radial = (dtype == 4) or (
        bool(re.search(r"(?<![A-Za-z])R\s*\d", txt))
        and not any(ch in txt for ch in ("⌀", "∅", "Ø", "ø", "Φ", "φ"))
    )
    expected_nom = (old_radius if is_radial else old_diam) * dim_lfac
    nom_vals = _extract_dim_nominal_values(dim_ent, dim_lfac=dim_lfac)
    if not any(isclose(v, expected_nom, rel_tol=0.0, abs_tol=max(1e-3, expected_nom * 0.015)) for v in nom_vals):
        return False, is_radial, None

    # Check strict geometric proximity of the dimension's definition points to one of the target circles
    pts: list[tuple[float, float]] = []
    for attr in ("defpoint", "defpoint2", "defpoint3", "defpoint4"):
        if dim_ent.dxf.hasattr(attr):
            p = getattr(dim_ent.dxf, attr)
            pts.append((float(p.x), float(p.y)))
    if not pts:
        return False, is_radial, None

    for cx, cy, old_r in target_Geom:
        geom_tol = max(0.05, old_r * 0.08)
        if dtype in {3, 4}:  # native diameter (3) or radius (4) dimension
            if any(
                hypot(px - cx, py - cy) <= geom_tol
                or abs(hypot(px - cx, py - cy) - old_r) <= geom_tol
                for px, py in pts
            ):
                return True, is_radial, (cx, cy)
        elif dim_ent.dxf.hasattr("defpoint2") and dim_ent.dxf.hasattr("defpoint3"):
            # Linear diameter dimension spanning across the circle's two opposite sides (rotation-invariant & cross-part safe)
            p2 = dim_ent.dxf.defpoint2
            p3 = dim_ent.dxf.defpoint3
            dx_s = float(p3.x - p2.x)
            dy_s = float(p3.y - p2.y)
            span = hypot(dx_s, dy_s)
            if span > 1e-6 and abs(span - 2.0 * old_r) <= geom_tol:
                mx, my = 0.5 * float(p2.x + p3.x), 0.5 * float(p2.y + p3.y)
                ux, uy = dx_s / span, dy_s / span
                along = abs((cx - mx) * ux + (cy - my) * uy)
                perp = abs(-(cx - mx) * uy + (cy - my) * ux)
                if along <= geom_tol and perp <= max(old_r * 4.0, 24.0):
                    return True, is_radial, (cx, cy)
    return False, is_radial, None


def _replace_exact_nominal_token(text: str, old_val: float, new_val: float) -> str:
    """Replace standalone numeric value `old_val` with `new_val` without corrupting longer numbers like `120`."""
    if not text or text == "<>":
        return text
    old_s = f"{old_val:g}"
    new_s = f"{round(new_val, 6):g}"
    # Avoid replacing multiplicity prefix in "4×⌀12" when old_val happens to equal 4:
    # split optional "N×" prefix first and only replace in the nominal body!
    m_mult = re.match(r"^(?P<mult>\d+\s*[×xX*-]\s*)(?P<rest>.+)$", text)
    if m_mult:
        prefix_mult = m_mult.group("mult")
        rest = m_mult.group("rest")
    else:
        prefix_mult = ""
        rest = text
    # Split off tolerance suffix ("±..." or "(...)") so tolerances are never altered
    m_tol = re.search(r"(\s*(?:±|\().*)$", rest)
    if m_tol:
        nom_part = rest[: m_tol.start()]
        tol_part = m_tol.group(1)
    else:
        nom_part = rest
        tol_part = ""
    pat = re.compile(rf"(?<![0-9.]){re.escape(old_s)}(?:\.0+)?(?![0-9.])")
    updated_nom = pat.sub(new_s, nom_part, count=1)
    if updated_nom == nom_part:
        num_pat = re.compile(r"(?<![0-9.])\d+(?:\.\d+)?(?![0-9.])")
        for m_num in num_pat.finditer(nom_part):
            tok_val = float(m_num.group(0))
            if isclose(tok_val, old_val, rel_tol=1e-3, abs_tol=max(1e-3, abs(old_val) * 1e-3)):
                updated_nom = nom_part[: m_num.start()] + new_s + nom_part[m_num.end() :]
                break
    return f"{prefix_mult}{updated_nom}{tol_part}"


def _find_associated_circle_dimensions(
    doc: ezdxf.document.Drawing,
    msp: Any,
    circle_geoms: Sequence[tuple[float, float, float]],
) -> dict[str, tuple[bool, tuple[float, float], float, float]]:
    """Match DIMENSION entities geometrically attached to any `(cx, cy, old_radius)` WCS circle."""
    by_radius: dict[float, list[tuple[float, float, float]]] = {}
    for cx, cy, radius in circle_geoms:
        if radius > 1e-9:
            by_radius.setdefault(round(float(radius), 6), []).append((float(cx), float(cy), float(radius)))
    assoc_dims: dict[str, tuple[bool, tuple[float, float], float, float]] = {}
    if not by_radius:
        return assoc_dims
    for ent in msp.query("DIMENSION"):
        dim_lfac_ent = resolve_effective_dimlfac(doc, ent)
        for _, target_geom in by_radius.items():
            old_r = target_geom[0][2]
            matched, radial, center = _match_associated_circle_dimension(
                ent, target_geom, 2.0 * old_r, old_r, dim_lfac=dim_lfac_ent
            )
            if matched and center is not None:
                assoc_dims[str(ent.dxf.handle).upper()] = (radial, center, old_r, dim_lfac_ent)
                break
    return assoc_dims


def _sync_associated_circle_dimensions(
    d: ezdxf.document.Drawing,
    assoc_dims: dict[str, tuple[bool, tuple[float, float], float, float]],
    new_radius: float,
) -> None:
    """Update text, definition points, and rendered block of associated circle DIMENSION entities."""
    if not assoc_dims:
        return
    new_diam = round(2.0 * new_radius, 6)
    for ent in d.modelspace():
        eh = str(ent.dxf.handle).upper()
        if eh not in assoc_dims or ent.dxftype() != "DIMENSION":
            continue
        is_rad_dim, (cx, cy), old_radius, d_lfac = assoc_dims[eh]
        old_v = (old_radius if is_rad_dim else 2.0 * old_radius) * d_lfac
        new_v = (new_radius if is_rad_dim else new_diam) * d_lfac
        cur_txt = str(ent.dxf.get("text", ""))
        if cur_txt and cur_txt != "<>":
            ent.dxf.text = _replace_exact_nominal_token(cur_txt, old_v, new_v)
        dtype = int(ent.dxf.get("dimtype", 0)) & 7
        scale_ratio = (new_radius / old_radius) if old_radius > 1e-9 else 1.0
        if dtype in {3, 4}:
            for attr in ("defpoint", "defpoint4"):
                if ent.dxf.hasattr(attr):
                    pt = getattr(ent.dxf, attr)
                    vx, vy = float(pt.x) - cx, float(pt.y) - cy
                    if abs(hypot(vx, vy) - old_radius) <= max(0.05, old_radius * 0.08):
                        setattr(ent.dxf, attr, (cx + vx * scale_ratio, cy + vy * scale_ratio, float(pt.z)))
        elif ent.dxf.hasattr("defpoint2") and ent.dxf.hasattr("defpoint3"):
            p2, p3 = ent.dxf.defpoint2, ent.dxf.defpoint3
            mx, my = 0.5 * float(p2.x + p3.x), 0.5 * float(p2.y + p3.y)
            ent.dxf.defpoint2 = (
                mx + (float(p2.x) - mx) * scale_ratio,
                my + (float(p2.y) - my) * scale_ratio,
                float(p2.z),
            )
            ent.dxf.defpoint3 = (
                mx + (float(p3.x) - mx) * scale_ratio,
                my + (float(p3.y) - my) * scale_ratio,
                float(p3.z),
            )
        _render_dimension_with_arrow_fallback(d, ent)


_GROUP_CALLOUT_MULT_RE = re.compile(
    r"^(?P<lead>\s*)(?P<cnt>\d+)(?P<sep>\s*[×xX*-]\s*)(?P<sym>(?:%%[cC]|[⌀∅ØøΦφФфRr])\s*)?(?P<val>\d+(?:\.\d+)?)(?P<tail>.*)$"
)


def _format_remaining_group_callout_text(raw_text: str, rem_count: int) -> str:
    """Rewrite `N×⌀D...` to `(N-k)×⌀D...` (or `⌀D...` when `rem_count == 1`)."""
    m = _GROUP_CALLOUT_MULT_RE.match(raw_text)
    if not m:
        return raw_text
    lead = m.group("lead") or ""
    sep = m.group("sep")
    sym = m.group("sym") or ""
    val_s = m.group("val")
    tail = m.group("tail") or ""
    if rem_count <= 1:
        cleaned_tail = re.sub(
            r"\s*均布(?:于?\s*(?:%%[cC]|[⌀∅ØøΦφФф])?\s*\d+(?:\.\d+)?)?",
            "",
            tail,
        )
        return f"{lead}{sym}{val_s}{cleaned_tail}"
    return f"{lead}{rem_count}{sep}{sym}{val_s}{tail}"


def _collect_all_doc_solid_circles_wcs(doc: ezdxf.document.Drawing) -> list[tuple[str, float, float, float]]:
    """Return `[(carrier_handle, cx, cy, radius), ...]` for all solid CIRCLEs and virtual INSERT circles."""
    out: list[tuple[str, float, float, float]] = []
    for ent in doc.modelspace():
        if not ent.is_alive:
            continue
        eh = str(ent.dxf.handle).upper()
        dt = ent.dxftype()
        if dt == "CIRCLE" and str(ent.dxf.get("layer", "")).upper() != "CENTER":
            cx, cy = _circle_wcs_center_2d(ent)
            out.append((eh, cx, cy, float(ent.dxf.radius)))
        elif dt == "INSERT":
            for vc in _iter_virtual_circles_recursive(ent, doc=doc):
                cx, cy = _circle_wcs_center_2d(vc)
                out.append((eh, cx, cy, float(vc.dxf.radius)))
    return out


def _plan_group_circle_callout_splits(
    doc: ezdxf.document.Drawing,
    resized_geoms: Sequence[tuple[float, float, float]],
    new_radius: float,
    *,
    is_radius: bool,
    assoc_dims: dict[str, tuple[bool, tuple[float, float], float, float]],
) -> tuple[list[str], list[dict[str, Any]]]:
    """Detect `N×⌀D` group callouts when `1 <= k < N` holes are resized (or non-DIM group callouts when `k == N`).

    Removes split group DIMENSIONs from `assoc_dims` in-place so they are not blindly rewritten to `N×⌀D_new`,
    and returns `(extra_touched_handles, split_ops)` for execution inside the atomic mutator.
    """
    if not resized_geoms:
        return [], []

    from .post_verify import _extract_part_contours_2d as _part_contours, _point_in_poly_2d as _point_in_poly

    all_circles = _collect_all_doc_solid_circles_wcs(doc)
    part_polys = _part_contours(doc)
    doc_lfac = resolve_document_dimlfac(doc)
    msp = doc.modelspace()

    by_old_r: dict[float, list[tuple[float, float, float]]] = {}
    for cx, cy, r in resized_geoms:
        if r > 1e-9:
            by_old_r.setdefault(round(float(r), 4), []).append((float(cx), float(cy), float(r)))

    extra_handles: list[str] = []
    ops: list[dict[str, Any]] = []

    for _, tgt_list in by_old_r.items():
        old_r = tgt_list[0][2]
        r_tol = max(1e-3, old_r * 0.02)
        # Partition targets by enclosing part contour if multiple parts exist on the sheet
        part_buckets: dict[int, list[tuple[float, float, float]]] = {}
        for tcx, tcy, tr in tgt_list:
            p_idx = next(
                (idx for idx, (_, poly, _) in enumerate(part_polys) if _point_in_poly(tcx, tcy, poly)),
                -1,
            )
            part_buckets.setdefault(p_idx, []).append((tcx, tcy, tr))

        for p_idx, sub_targets in part_buckets.items():
            if p_idx >= 0:
                poly_ref = part_polys[p_idx][1]
                peers_all = [
                    (ch, cx, cy, cr)
                    for ch, cx, cy, cr in all_circles
                    if abs(cr - old_r) <= r_tol and _point_in_poly(cx, cy, poly_ref)
                ]
            else:
                reach = max(280.0, old_r * 36.0)
                peers_all = [
                    (ch, cx, cy, cr)
                    for ch, cx, cy, cr in all_circles
                    if abs(cr - old_r) <= r_tol
                    and any(hypot(cx - tx, cy - ty) <= reach for tx, ty, _ in sub_targets)
                ]

            surviving_peers: list[tuple[float, float, float]] = []
            resized_peers: list[tuple[float, float, float]] = []
            used_tgt: set[int] = set()
            for _, cx, cy, cr in peers_all:
                hit_t = next(
                    (
                        ti
                        for ti, (tx, ty, _) in enumerate(sub_targets)
                        if ti not in used_tgt and hypot(cx - tx, cy - ty) <= max(0.05, old_r * 0.08)
                    ),
                    None,
                )
                if hit_t is not None:
                    used_tgt.add(hit_t)
                    resized_peers.append((cx, cy, cr))
                else:
                    surviving_peers.append((cx, cy, cr))
            if not resized_peers:
                resized_peers = list(sub_targets)

            k_resized = len(resized_peers)
            peer_geom_seq = [(cx, cy, cr) for _, cx, cy, cr in peers_all] or list(sub_targets)
            group_cx = sum(p[0] for p in peer_geom_seq) / len(peer_geom_seq)
            group_cy = sum(p[1] for p in peer_geom_seq) / len(peer_geom_seq)

            # Search DIMENSION, MULTILEADER, and standalone TEXT/MTEXT for `N×⌀D` belonging to this peer group
            matched_callouts: list[dict[str, Any]] = []
            for ent in msp:
                if not ent.is_alive:
                    continue
                eh = str(ent.dxf.handle).upper()
                dt = ent.dxftype()
                if dt == "DIMENSION":
                    raw_t = str(ent.dxf.get("text", "") or "")
                    m_gc = _GROUP_CALLOUT_MULT_RE.match(raw_t)
                    if not m_gc:
                        continue
                    n_cnt = int(m_gc.group("cnt"))
                    if n_cnt < 2:
                        continue
                    d_lfac = resolve_effective_dimlfac(doc, ent)
                    matched_p, is_rad_d, matched_c = _match_associated_circle_dimension(
                        ent, peer_geom_seq, 2.0 * old_r, old_r, dim_lfac=d_lfac
                    )
                    if not matched_p:
                        # Also check bolt-circle centroid group callout (e.g. `6×⌀10` placed on PCD/outer circle)
                        sym_s = (m_gc.group("sym") or "").strip()
                        is_rad_d = sym_s.upper().startswith("R")
                        exp_v = (old_r if is_rad_d else 2.0 * old_r) * d_lfac
                        if not isclose(float(m_gc.group("val")), exp_v, rel_tol=0.0, abs_tol=max(1e-3, exp_v * 0.015)):
                            continue
                        if p_idx >= 0 and ent.dxf.hasattr("text_midpoint"):
                            tm = ent.dxf.text_midpoint
                            if not _point_in_poly(float(tm.x), float(tm.y), part_polys[p_idx][1]):
                                continue
                        matched_c = None
                    matched_callouts.append(
                        {
                            "entity_type": "DIMENSION",
                            "handle": eh,
                            "raw_text": raw_t,
                            "orig_count": n_cnt,
                            "is_radial": is_rad_d,
                            "anchor_center": matched_c,
                            "dim_lfac": d_lfac,
                            "layer": str(ent.dxf.get("layer", "DIM") or "DIM"),
                            "dimstyle": str(ent.dxf.get("dimstyle", "") or ""),
                        }
                    )
                elif dt == "MULTILEADER":
                    try:
                        ctx = ent.context
                        raw_t = str(ctx.mtext.default_content) if ctx.mtext is not None else ""
                    except Exception:
                        raw_t = ""
                    plain_t = re.sub(r"\\[A-Za-z][^;]*;|[{}]", "", raw_t).strip()
                    m_gc = _GROUP_CALLOUT_MULT_RE.match(plain_t)
                    if not m_gc or int(m_gc.group("cnt")) < 2:
                        continue
                    sym_s = (m_gc.group("sym") or "").strip()
                    is_rad_m = sym_s.upper().startswith("R")
                    exp_v = (old_r if is_rad_m else 2.0 * old_r) * doc_lfac
                    if not isclose(float(m_gc.group("val")), exp_v, rel_tol=0.0, abs_tol=max(1e-3, exp_v * 0.015)):
                        continue
                    anchor_c: tuple[float, float] | None = None
                    try:
                        for ld in ent.context.leaders:
                            for ln in ld.lines:
                                if ln.vertices:
                                    lx, ly = float(ln.vertices[0].x), float(ln.vertices[0].y)
                                    for pcx, pcy, pcr in peer_geom_seq:
                                        if abs(hypot(lx - pcx, ly - pcy) - pcr) <= max(0.8, pcr * 0.15) or hypot(lx - pcx, ly - pcy) <= max(0.8, pcr * 0.2):
                                            anchor_c = (pcx, pcy)
                                            break
                    except Exception:
                        anchor_c = None
                    matched_callouts.append(
                        {
                            "entity_type": "MULTILEADER",
                            "handle": eh,
                            "raw_text": plain_t,
                            "orig_count": int(m_gc.group("cnt")),
                            "is_radial": is_rad_m,
                            "anchor_center": anchor_c,
                            "dim_lfac": doc_lfac,
                            "layer": str(ent.dxf.get("layer", "DIM") or "DIM"),
                            "dimstyle": "",
                        }
                    )
                elif dt in {"TEXT", "MTEXT"}:
                    raw_t = str(ent.dxf.get("text", "") or "") if dt == "TEXT" else ent.plain_text().strip()
                    m_gc = _GROUP_CALLOUT_MULT_RE.match(raw_t)
                    if not m_gc or int(m_gc.group("cnt")) < 2 or not (m_gc.group("sym") or "").strip():
                        continue
                    sym_s = (m_gc.group("sym") or "").strip()
                    is_rad_t = sym_s.upper().startswith("R")
                    exp_v = (old_r if is_rad_t else 2.0 * old_r) * doc_lfac
                    if not isclose(float(m_gc.group("val")), exp_v, rel_tol=0.0, abs_tol=max(1e-3, exp_v * 0.015)):
                        continue
                    anc_xy = _entity_anchor_xy(ent)
                    if anc_xy is not None:
                        if p_idx >= 0:
                            px0, py0, px1, py1 = part_polys[p_idx][2]
                            pad_p = max(40.0, old_r * 8.0)
                            if not (px0 - pad_p <= anc_xy[0] <= px1 + pad_p and py0 - pad_p <= anc_xy[1] <= py1 + pad_p):
                                continue
                        elif not any(hypot(anc_xy[0] - pcx, anc_xy[1] - pcy) <= max(200.0, old_r * 30.0) for pcx, pcy, _ in peer_geom_seq):
                            continue
                    matched_callouts.append(
                        {
                            "entity_type": dt,
                            "handle": eh,
                            "raw_text": raw_t,
                            "orig_count": int(m_gc.group("cnt")),
                            "is_radial": is_rad_t,
                            "anchor_center": None,
                            "dim_lfac": doc_lfac,
                            "layer": str(ent.dxf.get("layer", "DIM") or "DIM"),
                            "dimstyle": "",
                        }
                    )

            for mc in matched_callouts:
                gh = mc["handle"]
                n_orig = mc["orig_count"]
                if k_resized < n_orig:
                    # Partial group resize: split into (N - k)×⌀D_old + new k×⌀D_new (or ⌀D_new)!
                    assoc_dims.pop(gh, None)
                    if gh not in extra_handles:
                        extra_handles.append(gh)
                    rem_count = len(surviving_peers) if (0 < len(surviving_peers) < n_orig) else (n_orig - k_resized)
                    rem_text = _format_remaining_group_callout_text(mc["raw_text"], rem_count)
                    reanchor_delta: tuple[float, float] | None = None
                    anc_c = mc["anchor_center"]
                    if anc_c is not None and surviving_peers:
                        was_on_resized = any(
                            hypot(anc_c[0] - rx, anc_c[1] - ry) <= max(0.08, old_r * 0.1)
                            for rx, ry, _ in resized_peers
                        )
                        if was_on_resized:
                            best_surv = min(surviving_peers, key=lambda sp: hypot(sp[0] - anc_c[0], sp[1] - anc_c[1]))
                            reanchor_delta = (best_surv[0] - anc_c[0], best_surv[1] - anc_c[1])
                    # Also check if any LEADER tip points to a resized circle near this TEXT/MTEXT
                    paired_leader_h: str | None = None
                    paired_leader_delta: tuple[float, float] | None = None
                    if mc["entity_type"] in {"TEXT", "MTEXT"} and surviving_peers:
                        t_anc = _entity_anchor_xy(msp.entitydb.get(gh)) if hasattr(msp, "entitydb") else None
                        for l_ent in msp.query("LEADER"):
                            verts = [(float(vx), float(vy)) for vx, vy, *_ in l_ent.vertices]
                            if len(verts) < 2:
                                continue
                            if t_anc is not None and hypot(verts[-1][0] - t_anc[0], verts[-1][1] - t_anc[1]) > max(35.0, old_r * 6.0):
                                continue
                            tip_x, tip_y = verts[0]
                            hit_res = next(
                                (
                                    (rx, ry)
                                    for rx, ry, rr in resized_peers
                                    if abs(hypot(tip_x - rx, tip_y - ry) - rr) <= max(0.8, rr * 0.15)
                                    or hypot(tip_x - rx, tip_y - ry) <= max(0.8, rr * 0.2)
                                ),
                                None,
                            )
                            if hit_res is not None:
                                best_surv = min(surviving_peers, key=lambda sp: hypot(sp[0] - hit_res[0], sp[1] - hit_res[1]))
                                paired_leader_h = str(l_ent.dxf.handle).upper()
                                paired_leader_delta = (best_surv[0] - hit_res[0], best_surv[1] - hit_res[1])
                                if paired_leader_h not in extra_handles:
                                    extra_handles.append(paired_leader_h)
                                break

                    has_indiv_new_dim = any(
                        hypot(ac[0] - rx, ac[1] - ry) <= max(0.08, old_r * 0.1)
                        for _, ac, _, _ in assoc_dims.values()
                        for rx, ry, _ in resized_peers
                    )
                    ops.append(
                        {
                            "kind": "split",
                            "handle": gh,
                            "entity_type": mc["entity_type"],
                            "rem_text": rem_text,
                            "reanchor_delta": reanchor_delta,
                            "paired_leader_handle": paired_leader_h,
                            "paired_leader_delta": paired_leader_delta,
                            "spawn_new_dim": not has_indiv_new_dim,
                            "new_anchor": (resized_peers[0][0], resized_peers[0][1]),
                            "group_centroid": (group_cx, group_cy),
                            "k_resized": k_resized,
                            "new_radius": new_radius,
                            "is_radial": bool(is_radius or mc["is_radial"]),
                            "dim_lfac": mc["dim_lfac"],
                            "layer": mc["layer"],
                            "dimstyle": mc["dimstyle"],
                        }
                    )
                elif len(surviving_peers) == 0 and mc["entity_type"] != "DIMENSION":
                    # Full group resized, callout lives on MULTILEADER / TEXT / MTEXT -> update nominal in-place!
                    if gh not in extra_handles:
                        extra_handles.append(gh)
                    old_v_g = (old_r if mc["is_radial"] else 2.0 * old_r) * mc["dim_lfac"]
                    new_v_g = (new_radius if mc["is_radial"] else 2.0 * new_radius) * mc["dim_lfac"]
                    ops.append(
                        {
                            "kind": "update_full_non_dim",
                            "handle": gh,
                            "entity_type": mc["entity_type"],
                            "new_text": _replace_exact_nominal_token(mc["raw_text"], old_v_g, new_v_g),
                        }
                    )
    return extra_handles, ops


def _apply_group_circle_callout_splits(
    d: ezdxf.document.Drawing,
    ops: Sequence[dict[str, Any]],
    hs: list[str],
) -> list[str]:
    """Execute planned group callout splits/updates and return newly spawned DIMENSION handles."""
    if not ops:
        return []
    msp_d = d.modelspace()
    by_h = {str(e.dxf.handle).upper(): e for e in msp_d if e.is_alive}
    spawned_handles: list[str] = []

    for op in ops:
        ent = by_h.get(op["handle"])
        if ent is None:
            continue
        if op["kind"] == "update_full_non_dim":
            nt = op["new_text"]
            if ent.dxftype() == "TEXT":
                ent.dxf.text = nt
            elif ent.dxftype() == "MTEXT":
                ent.text = nt
            elif ent.dxftype() == "MULTILEADER":
                try:
                    if ent.context.mtext is not None:
                        ent.context.mtext.default_content = nt
                except Exception:
                    pass
            continue

        # `kind == "split"`
        rem_txt = op["rem_text"]
        delta = op.get("reanchor_delta")
        if ent.dxftype() == "DIMENSION":
            if delta is not None:
                ent.transform(Matrix44.translate(float(delta[0]), float(delta[1]), 0.0))
            ent.dxf.text = rem_txt
            _render_dimension_with_arrow_fallback(d, ent)
        elif ent.dxftype() == "TEXT":
            ent.dxf.text = rem_txt
        elif ent.dxftype() == "MTEXT":
            ent.text = rem_txt
        elif ent.dxftype() == "MULTILEADER":
            if delta is not None:
                ent.transform(Matrix44.translate(float(delta[0]), float(delta[1]), 0.0))
            try:
                if ent.context.mtext is not None:
                    ent.context.mtext.default_content = rem_txt
            except Exception:
                pass

        pl_h = op.get("paired_leader_handle")
        pl_delta = op.get("paired_leader_delta")
        if pl_h and pl_delta is not None and pl_h in by_h:
            l_ent = by_h[pl_h]
            if l_ent.dxftype() == "LEADER":
                verts = [(float(vx), float(vy)) for vx, vy, *_ in l_ent.vertices]
                if verts:
                    verts[0] = (verts[0][0] + float(pl_delta[0]), verts[0][1] + float(pl_delta[1]))
                    l_ent.set_vertices(verts)

        if op.get("spawn_new_dim"):
            rcx, rcy = op["new_anchor"]
            gcx, gcy = op["group_centroid"]
            new_r = float(op["new_radius"])
            is_rad = bool(op["is_radial"])
            k_res = int(op["k_resized"])
            d_lfac = float(op["dim_lfac"])
            nom_v = round((new_r if is_rad else 2.0 * new_r) * d_lfac, 4)
            sym = "R" if is_rad else "⌀"
            new_lbl = f"{sym}{nom_v:g}" if k_res <= 1 else f"{k_res}×{sym}{nom_v:g}"
            vx, vy = rcx - gcx, rcy - gcy
            ang_deg = degrees(atan2(vy, vx)) if hypot(vx, vy) > 1e-3 else 45.0
            dim_layer = str(op.get("layer") or "DIM")
            if dim_layer not in d.layers:
                d.layers.add(dim_layer, color=3)
            dim_attribs: dict[str, Any] = {"layer": dim_layer}
            ds_name = str(op.get("dimstyle") or "")
            if ds_name and ds_name in d.dimstyles:
                dim_attribs["dimstyle"] = ds_name
            dist_out = max(new_r * 2.2, new_r + 8.0)
            rad_ang = radians(ang_deg)
            loc_xy = (rcx + dist_out * cos(rad_ang), rcy + dist_out * sin(rad_ang))
            if is_rad:
                new_dim = msp_d.add_radius_dim(
                    center=(rcx, rcy),
                    radius=new_r,
                    location=loc_xy,
                    text=new_lbl,
                    dxfattribs=dim_attribs,
                )
            else:
                new_dim = msp_d.add_diameter_dim(
                    center=(rcx, rcy),
                    radius=new_r,
                    location=loc_xy,
                    text=new_lbl,
                    dxfattribs=dim_attribs,
                )
            _render_dimension_with_arrow_fallback(d, new_dim.dimension)
            nh = str(new_dim.dimension.dxf.handle).upper()
            if nh not in hs:
                hs.append(nh)
            spawned_handles.append(nh)
    return spawned_handles


def _sync_concentric_hatch_islands(
    d: ezdxf.document.Drawing,
    resized_geoms: Sequence[tuple[float, float, float]],
    new_radius: float,
    *,
    plan_only: bool = False,
) -> list[str]:
    """Find concentric island dependencies, applying the resize only during execution."""
    if not resized_geoms or new_radius <= 0:
        return []
    modified_hatches: list[str] = []
    for ent in d.modelspace():
        if not ent.is_alive or ent.dxftype() != "HATCH":
            continue
        changed_this_hatch = False
        ocs = ent.ocs()
        elev_z = float(ent.dxf.elevation.z) if ent.dxf.hasattr("elevation") else 0.0
        for path in ent.paths:
            edges = getattr(path, "edges", None)
            if edges is not None:
                # 1. ArcEdge full circle or concentric arc island
                for edge in edges:
                    etype = getattr(edge, "EDGE_TYPE", type(edge).__name__)
                    if etype == "ArcEdge":
                        ec = edge.center
                        ew = ocs.to_wcs((float(ec.x), float(ec.y), elev_z))
                        wcx, wcy = float(ew.x), float(ew.y)
                        er = float(edge.radius)
                        for cx, cy, old_r in resized_geoms:
                            tol_h = max(0.08, old_r * 0.08)
                            if hypot(wcx - cx, wcy - cy) <= tol_h and abs(er - old_r) <= tol_h:
                                if not plan_only:
                                    edge.radius = float(new_radius)
                                changed_this_hatch = True
                                break
                # 2. Polygonal circle approximation via LineEdge loop (>= 8 edges)
                if len(edges) >= 8 and all(getattr(e, "EDGE_TYPE", type(e).__name__) == "LineEdge" for e in edges):
                    for cx, cy, old_r in resized_geoms:
                        if old_r <= 1e-9:
                            continue
                        oc = ocs.from_wcs((cx, cy, 0.0))
                        ocx, ocy = float(oc.x), float(oc.y)
                        tol_h = max(0.12, old_r * 0.08)
                        if all(
                            abs(hypot(float(le.start.x) - ocx, float(le.start.y) - ocy) - old_r) <= tol_h
                            and abs(hypot(float(le.end.x) - ocx, float(le.end.y) - ocy) - old_r) <= tol_h
                            for le in edges
                        ):
                            if plan_only:
                                changed_this_hatch = True
                                break
                            ratio = new_radius / old_r
                            for le in edges:
                                le.start = (
                                    ocx + (float(le.start.x) - ocx) * ratio,
                                    ocy + (float(le.start.y) - ocy) * ratio,
                                )
                                le.end = (
                                    ocx + (float(le.end.x) - ocx) * ratio,
                                    ocy + (float(le.end.y) - ocy) * ratio,
                                )
                            changed_this_hatch = True
                            break
            else:
                verts = list(getattr(path, "vertices", ()))
                is_closed = bool(getattr(path, "is_closed", False))
                if len(verts) >= 2 and (is_closed or hypot(verts[0][0] - verts[-1][0], verts[0][1] - verts[-1][1]) <= 1e-3):
                    has_bulge = any(abs(float(v[2])) > 0.15 for v in verts if len(v) >= 3)
                    if has_bulge or len(verts) >= 8:
                        for cx, cy, old_r in resized_geoms:
                            if old_r <= 1e-9:
                                continue
                            oc = ocs.from_wcs((cx, cy, 0.0))
                            ocx, ocy = float(oc.x), float(oc.y)
                            tol_h = max(0.12, old_r * 0.08)
                            if all(abs(hypot(float(v[0]) - ocx, float(v[1]) - ocy) - old_r) <= tol_h for v in verts):
                                ratio = new_radius / old_r
                                new_verts = [
                                    (
                                        ocx + (float(v[0]) - ocx) * ratio,
                                        ocy + (float(v[1]) - ocy) * ratio,
                                        float(v[2]) if len(v) >= 3 else 0.0,
                                    )
                                    for v in verts
                                ]
                                if not plan_only:
                                    path.set_vertices(new_verts, is_closed=is_closed)
                                changed_this_hatch = True
                                break
        if changed_this_hatch:
            hh = str(ent.dxf.handle).upper()
            if hh not in modified_hatches:
                modified_hatches.append(hh)
    return modified_hatches


def _probe_additions(
    before: ezdxf.document.Drawing, probe: ezdxf.document.Drawing, probe_handles: Sequence[str],
) -> list[tuple[str, str]]:
    """Only materialized modelspace leaves survive a nested INSERT rehearsal."""
    logged = set(probe_handles)
    return [
        (ent.dxftype(), ent.dxf.layer)
        for ent in probe.modelspace()
        if ent.dxf.handle.upper() in logged and ent.dxf.handle not in before.entitydb
    ]


def _callout_additions(ops: Sequence[dict[str, Any]]) -> list[tuple[str, str]]:
    return [("DIMENSION", str(op.get("layer") or "DIM")) for op in ops if op.get("spawn_new_dim")]


def _resolve_regression_vault(src_path: Path, explicit_vault: Path | str | None) -> Path | None:
    if explicit_vault is not None:
        v = Path(explicit_vault).expanduser().resolve()
        return v if v.is_dir() else None
    for anc in (src_path.parent, src_path.parent.parent, src_path.parent.parent.parent, src_path.parent.parent.parent.parent):
        cand = anc / ".cad-memory" / "regressions"
        if cand.is_dir():
            return cand
    return None


def _infer_doc_part_family(msp: Any, scale_mm: float, prompt_text: str) -> str:
    if re.search(r"法兰|flange", prompt_text, re.IGNORECASE):
        return "flange"
    ents = [e for e in msp if e.is_alive]
    for e in ents:
        if "FLANGE" in str(e.dxf.get("layer", "")).upper():
            return "flange"
        if e.dxftype() == "TEXT" and re.search(r"法兰|flange", str(e.dxf.get("text", "")), re.IGNORECASE):
            return "flange"
    if detect_bolt_circle_summary_mm(ents, scale_mm) is not None:
        return "flange"
    return "*"


def _leaf_in_marquee_box(ve: Any, box: tuple[float, float, float, float]) -> bool:
    if ve.dxftype() in {"CIRCLE", "ARC"}:
        return _circle_within_box(ve, box)
    return _entity_within_box(ve, box)


def _iter_block_children_wcs_safe(
    doc_obj: ezdxf.document.Drawing,
    cell_ins: Any,
) -> list[Any] | None:
    bname = str(cell_ins.dxf.get("name", "") or "")
    canon = next((str(b.name) for b in doc_obj.blocks if str(b.name).casefold() == bname.casefold()), None)
    if canon is None:
        return None
    blk_def = doc_obj.blocks.get(canon)
    if blk_def is None or getattr(blk_def, "is_xref", False) or getattr(blk_def, "is_xref_overlay", False):
        return None
    sx = abs(float(cell_ins.dxf.get("xscale", 1.0) or 1.0))
    sy = abs(float(cell_ins.dxf.get("yscale", 1.0) or 1.0))
    has_nested_arr = any(_is_array_insert(be) for be in blk_def if be.dxftype() == "INSERT")
    if has_nested_arr and (not isclose(sx, 1.0, abs_tol=1e-4) or not isclose(sy, 1.0, abs_tol=1e-4)):
        # Expand nested MINSERT cells in block space before applying scaled parent matrix
        m44 = cell_ins.matrix44()
        expanded: list[Any] = []
        for be in blk_def:
            if not be.is_alive:
                continue
            for sub_c in (_iter_insert_cells(be) if be.dxftype() == "INSERT" else [be]):
                cp = sub_c.copy()
                cp.transform(m44)
                expanded.append(cp)
        return expanded
    try:
        return list(cell_ins.virtual_entities())
    except Exception:
        return None


def _block_tree_contains_circles(
    d_obj: ezdxf.document.Drawing,
    raw_bname: str,
    *,
    visited: frozenset[str] = frozenset(),
    depth: int = 0,
) -> bool:
    """Return True if `raw_bname` (or any nested INSERT inside it) contains a CIRCLE or ARC."""
    if depth >= _MAX_BLOCK_NESTING_DEPTH or not raw_bname:
        return False
    cf = raw_bname.casefold()
    if cf in visited:
        return False
    canon = next((str(b.name) for b in d_obj.blocks if str(b.name).casefold() == cf), None)
    if canon is None:
        return False
    blk_def = d_obj.blocks.get(canon)
    if blk_def is None or getattr(blk_def, "is_xref", False):
        return False
    next_vis = visited | {cf}
    for be in blk_def:
        if not getattr(be, "is_alive", True):
            continue
        bdt = be.dxftype()
        if bdt in {"CIRCLE", "ARC"}:
            return True
        if bdt == "INSERT":
            if _block_tree_contains_circles(d_obj, str(be.dxf.get("name", "") or ""), visited=next_vis, depth=depth + 1):
                return True
    return False


def _explode_insert_one_level_safe(
    d_obj: ezdxf.document.Drawing,
    msp_obj: Any,
    ins_ent: Any,
) -> list[Any]:
    bname = str(ins_ent.dxf.get("name", "") or "")
    ins_handle = str(ins_ent.dxf.get("handle", "") or "").upper()
    canon = next((str(b.name) for b in d_obj.blocks if str(b.name).casefold() == bname.casefold()), None)
    blk_def = d_obj.blocks.get(canon) if canon else None
    sx = abs(float(ins_ent.dxf.get("xscale", 1.0) or 1.0))
    sy = abs(float(ins_ent.dxf.get("yscale", 1.0) or 1.0))
    if not isclose(sx, sy, rel_tol=1e-4, abs_tol=1e-4) and _block_tree_contains_circles(d_obj, bname):
        raise RevisionError(
            f"块实例「{bname}」(#{ins_handle}) 存在非均匀缩放 (xscale={sx:g}, yscale={sy:g})，"
            "块内圆/圆弧在非等比缩放下已变形为椭圆，无法按圆孔拆解或修改直径；请先将块实例恢复为等比缩放 (xscale == yscale) 或按椭圆特征编辑。"
        )

    # Capture parent INSERT properties BEFORE explode/delete for AutoCAD 0-layer & ByBlock inheritance
    parent_layer = str(ins_ent.dxf.get("layer", "0") or "0")
    raw_pcolor = int(ins_ent.dxf.get("color", 256))
    parent_color = 7 if raw_pcolor == 0 else raw_pcolor
    parent_true_color = ins_ent.dxf.get("true_color") if ins_ent.dxf.hasattr("true_color") else None
    raw_pltype = str(ins_ent.dxf.get("linetype", "BYLAYER") or "BYLAYER")
    parent_linetype = "BYLAYER" if raw_pltype.upper() == "BYBLOCK" else raw_pltype
    raw_plw = int(ins_ent.dxf.get("lineweight", -1))
    parent_lineweight = -1 if raw_plw == -2 else raw_plw

    has_nested_arr = bool(blk_def and any(_is_array_insert(be) for be in blk_def if be.dxftype() == "INSERT"))
    if getattr(ins_ent, "has_extension_dict", False):
        try:
            ins_ent.discard_extension_dict()
        except Exception:
            pass
    if has_nested_arr and blk_def is not None and (not isclose(sx, 1.0, abs_tol=1e-4) or not isclose(sy, 1.0, abs_tol=1e-4)):
        m44 = ins_ent.matrix44()
        exploded_children: list[Any] = []
        for be in blk_def:
            if not be.is_alive:
                continue
            for sub_c in (_iter_insert_cells(be) if be.dxftype() == "INSERT" else [be]):
                cp = sub_c.copy()
                cp.transform(m44)
                msp_obj.add_entity(cp)
                exploded_children.append(cp)
        msp_obj.delete_entity(ins_ent)
    else:
        exploded_children = list(ins_ent.explode(msp_obj))

    for ch_ent in exploded_children:
        if getattr(ch_ent, "has_extension_dict", False):
            try:
                ch_ent.discard_extension_dict()
            except Exception:
                pass
        # AutoCAD layer "0" inheritance: child on layer "0" inherits parent INSERT's layer
        ch_layer = str(ch_ent.dxf.get("layer", "0") or "0")
        if ch_layer == "0" and parent_layer != "0":
            ch_ent.dxf.layer = parent_layer
        # AutoCAD ByBlock inheritance: color=0, linetype="BYBLOCK", lineweight=-2 inherit from parent INSERT
        if int(ch_ent.dxf.get("color", 256)) == 0:
            ch_ent.dxf.color = parent_color
            if parent_true_color is not None:
                ch_ent.dxf.true_color = parent_true_color
        if str(ch_ent.dxf.get("linetype", "BYLAYER") or "BYLAYER").upper() == "BYBLOCK":
            ch_ent.dxf.linetype = parent_linetype
        if int(ch_ent.dxf.get("lineweight", -1)) == -2:
            ch_ent.dxf.lineweight = parent_lineweight
    return exploded_children


def _point_touches_seg_2d(
    px: float,
    py: float,
    ax: float,
    ay: float,
    bx: float,
    by: float,
    tol: float,
) -> bool:
    dx, dy = bx - ax, by - ay
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq <= 1e-12:
        return hypot(px - ax, py - ay) <= tol
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg_len_sq))
    proj_x = ax + t * dx
    proj_y = ay + t * dy
    return hypot(px - proj_x, py - proj_y) <= tol


def _point_touches_any_geometry_2d(doc_obj: ezdxf.document.Drawing, px: float, py: float, tol: float = 0.25) -> bool:
    """Return True if `(px, py)` touches any surviving non-annotation geometric entity in `doc_obj`."""
    for ent in doc_obj.modelspace():
        if not ent.is_alive:
            continue
        dt = ent.dxftype()
        if dt in {"DIMENSION", "LEADER", "MULTILEADER", "TEXT", "MTEXT", "HATCH"}:
            continue
        if dt == "LINE":
            s, e = ent.dxf.start, ent.dxf.end
            if _point_touches_seg_2d(px, py, float(s.x), float(s.y), float(e.x), float(e.y), tol):
                return True
        elif dt in {"CIRCLE", "ARC"}:
            cx, cy = _circle_wcs_center_2d(ent)
            r = float(ent.dxf.radius)
            if hypot(px - cx, py - cy) <= tol or abs(hypot(px - cx, py - cy) - r) <= max(tol, r * 0.05):
                return True
        elif dt == "LWPOLYLINE":
            try:
                for ve in ent.virtual_entities():
                    vdt = ve.dxftype()
                    if vdt == "LINE":
                        s, e = ve.dxf.start, ve.dxf.end
                        if _point_touches_seg_2d(px, py, float(s.x), float(s.y), float(e.x), float(e.y), tol):
                            return True
                    elif vdt == "ARC":
                        cx, cy = _circle_wcs_center_2d(ve)
                        r = float(ve.dxf.radius)
                        if abs(hypot(px - cx, py - cy) - r) <= max(tol, r * 0.05):
                            return True
            except Exception:
                pts = [(float(x), float(y)) for x, y in ent.get_points("xy")]
                for idx in range(len(pts)):
                    p1 = pts[idx]
                    p2 = pts[(idx + 1) % len(pts)] if (ent.closed or idx + 1 < len(pts)) else None
                    if p2 is not None and _point_touches_seg_2d(px, py, p1[0], p1[1], p2[0], p2[1], tol):
                        return True
        elif dt == "INSERT":
            for cell in _iter_insert_cells(ent):
                try:
                    for ve in cell.virtual_entities():
                        vdt = ve.dxftype()
                        if vdt == "LINE":
                            s, e = ve.dxf.start, ve.dxf.end
                            if _point_touches_seg_2d(px, py, float(s.x), float(s.y), float(e.x), float(e.y), tol):
                                return True
                        elif vdt in {"CIRCLE", "ARC"}:
                            cx, cy = _circle_wcs_center_2d(ve)
                            r = float(ve.dxf.radius)
                            if hypot(px - cx, py - cy) <= tol or abs(hypot(px - cx, py - cy) - r) <= max(tol, r * 0.05):
                                return True
                except Exception:
                    continue
        else:
            try:
                ext = bbox.extents([ent])
                if ext.has_data and (
                    float(ext.extmin.x) - tol <= px <= float(ext.extmax.x) + tol
                    and float(ext.extmin.y) - tol <= py <= float(ext.extmax.y) + tol
                ):
                    return True
            except Exception:
                continue
    return False


def _cleanup_orphan_dims_and_hatch_after_delete(
    before_doc: ezdxf.document.Drawing,
    after_doc: ezdxf.document.Drawing,
    hs: list[str],
) -> tuple[list[str], list[str]]:
    """Clean up dangling orphan DIMENSIONs (and re-anchor/decrement surviving `N×⌀D` group callouts or inner HATCH hole islands).

    Returns `(deleted_orphan_dim_handles, updated_extra_handles)`.
    """
    before_circles: list[tuple[float, float, float]] = []
    for ent in before_doc.modelspace():
        if not ent.is_alive:
            continue
        dt = ent.dxftype()
        if dt in {"CIRCLE", "ARC"}:
            cx, cy = _circle_wcs_center_2d(ent)
            before_circles.append((cx, cy, float(ent.dxf.radius)))
        elif dt == "INSERT":
            for vc in _iter_virtual_circles_recursive(ent, doc=before_doc):
                cx, cy = _circle_wcs_center_2d(vc)
                before_circles.append((cx, cy, float(vc.dxf.radius)))

    surviving_circles: list[tuple[float, float, float]] = []
    surviving_solid_circles: list[tuple[float, float, float]] = []
    for ent in after_doc.modelspace():
        if not ent.is_alive:
            continue
        dt = ent.dxftype()
        if dt in {"CIRCLE", "ARC"}:
            cx, cy = _circle_wcs_center_2d(ent)
            r = float(ent.dxf.radius)
            surviving_circles.append((cx, cy, r))
            if dt == "CIRCLE" and str(ent.dxf.get("layer", "")).upper() != "CENTER":
                surviving_solid_circles.append((cx, cy, r))
        elif dt == "INSERT":
            for vc in _iter_virtual_circles_recursive(ent, doc=after_doc):
                cx, cy = _circle_wcs_center_2d(vc)
                r = float(vc.dxf.radius)
                surviving_circles.append((cx, cy, r))
                surviving_solid_circles.append((cx, cy, r))

    deleted_circles = [
        (bcx, bcy, br)
        for bcx, bcy, br in before_circles
        if not any(hypot(bcx - scx, bcy - scy) <= max(0.05, br * 0.05) and abs(br - sr) <= max(0.05, br * 0.05) for scx, scy, sr in surviving_circles)
    ]

    deleted_orphan_handles: list[str] = []
    updated_handles: list[str] = []
    msp_after = after_doc.modelspace()

    for ent in list(msp_after):
        if not ent.is_alive or ent.dxftype() != "DIMENSION":
            continue
        eh = str(ent.dxf.handle).upper()
        dtype = int(ent.dxf.get("dimtype", 0)) & 7
        d_lfac = resolve_effective_dimlfac(after_doc, ent)
        raw_t = str(ent.dxf.get("text", "") or "")
        m_gc = _GROUP_CALLOUT_MULT_RE.match(raw_t)

        if dtype in {3, 4}:
            # Check if still anchored on any surviving circle
            still_has_carrier = False
            pts: list[tuple[float, float]] = []
            for attr in ("defpoint", "defpoint4"):
                if ent.dxf.hasattr(attr):
                    p = getattr(ent.dxf, attr)
                    pts.append((float(p.x), float(p.y)))
            if dtype == 3 and ent.dxf.hasattr("defpoint") and ent.dxf.hasattr("defpoint4"):
                p1, p4 = ent.dxf.defpoint, ent.dxf.defpoint4
                dcx = 0.5 * (float(p1.x) + float(p4.x))
                dcy = 0.5 * (float(p1.y) + float(p4.y))
                dr = 0.5 * hypot(float(p4.x) - float(p1.x), float(p4.y) - float(p1.y))
                still_has_carrier = any(
                    hypot(scx - dcx, scy - dcy) <= max(0.15, sr * 0.12) and abs(sr - dr) <= max(0.15, sr * 0.08)
                    for scx, scy, sr in surviving_circles
                )
            elif dtype == 4 and ent.dxf.hasattr("defpoint"):
                p1 = ent.dxf.defpoint
                dcx, dcy = float(p1.x), float(p1.y)
                dr = hypot(float(ent.dxf.defpoint4.x) - dcx, float(ent.dxf.defpoint4.y) - dcy) if ent.dxf.hasattr("defpoint4") else 0.0
                still_has_carrier = any(
                    hypot(scx - dcx, scy - dcy) <= max(0.15, sr * 0.12)
                    and (dr <= 1e-6 or abs(sr - dr) <= max(0.15, sr * 0.08))
                    for scx, scy, sr in surviving_circles
                )

            was_on_deleted, _, del_center = (
                _match_associated_circle_dimension(
                    ent,
                    deleted_circles,
                    2.0 * deleted_circles[0][2] if len(deleted_circles) == 1 else 0.0,
                    deleted_circles[0][2] if len(deleted_circles) == 1 else 0.0,
                    dim_lfac=d_lfac,
                )
                if len(deleted_circles) == 1
                else (False, False, None)
            )
            matched_del_r: float | None = None
            if not still_has_carrier and deleted_circles:
                for dcx_c, dcy_c, dr_c in deleted_circles:
                    ok_d, _, mc_d = _match_associated_circle_dimension(ent, [(dcx_c, dcy_c, dr_c)], 2.0 * dr_c, dr_c, dim_lfac=d_lfac)
                    if ok_d and mc_d is not None:
                        was_on_deleted = True
                        del_center = mc_d
                        matched_del_r = dr_c
                        break
            elif len(deleted_circles) == 1 and was_on_deleted:
                matched_del_r = deleted_circles[0][2]

            if not still_has_carrier and (was_on_deleted or deleted_circles):
                if m_gc and int(m_gc.group("cnt")) >= 2 and matched_del_r is not None:
                    peers_rem = [
                        (scx, scy, sr)
                        for scx, scy, sr in surviving_solid_circles
                        if abs(sr - matched_del_r) <= max(1e-3, matched_del_r * 0.02)
                    ]
                    if peers_rem and del_center is not None:
                        best_p = min(peers_rem, key=lambda p: hypot(p[0] - del_center[0], p[1] - del_center[1]))
                        ent.transform(Matrix44.translate(best_p[0] - del_center[0], best_p[1] - del_center[1], 0.0))
                        ent.dxf.text = _format_remaining_group_callout_text(raw_t, len(peers_rem))
                        _render_dimension_with_arrow_fallback(after_doc, ent)
                        if eh not in hs:
                            hs.append(eh)
                        updated_handles.append(eh)
                        continue
                msp_after.delete_entity(ent)
                if eh not in hs:
                    hs.append(eh)
                deleted_orphan_handles.append(eh)
            elif still_has_carrier and m_gc and int(m_gc.group("cnt")) >= 2 and deleted_circles:
                # Carrier hole survived, but peer hole(s) of the same diameter in this group were deleted!
                for _, _, dr_c in deleted_circles:
                    ok_s, _, _ = _match_associated_circle_dimension(ent, surviving_solid_circles, 2.0 * dr_c, dr_c, dim_lfac=d_lfac)
                    if ok_s:
                        peers_rem = [
                            (scx, scy, sr)
                            for scx, scy, sr in surviving_solid_circles
                            if abs(sr - dr_c) <= max(1e-3, dr_c * 0.02)
                        ]
                        if 0 < len(peers_rem) < int(m_gc.group("cnt")):
                            ent.dxf.text = _format_remaining_group_callout_text(raw_t, len(peers_rem))
                            _render_dimension_with_arrow_fallback(after_doc, ent)
                            if eh not in hs:
                                hs.append(eh)
                            updated_handles.append(eh)
                        break

        elif dtype in {0, 1} and ent.dxf.hasattr("defpoint2") and ent.dxf.hasattr("defpoint3"):
            p2 = (float(ent.dxf.defpoint2.x), float(ent.dxf.defpoint2.y))
            p3 = (float(ent.dxf.defpoint3.x), float(ent.dxf.defpoint3.y))
            # Check if (p2, p3) depended on before_doc geometry and now dangles in empty space in after_doc
            touched_before_p2 = _point_touches_any_geometry_2d(before_doc, p2[0], p2[1], tol=0.35)
            touched_before_p3 = _point_touches_any_geometry_2d(before_doc, p3[0], p3[1], tol=0.35)
            touches_after_p2 = _point_touches_any_geometry_2d(after_doc, p2[0], p2[1], tol=0.35)
            touches_after_p3 = _point_touches_any_geometry_2d(after_doc, p3[0], p3[1], tol=0.35)
            was_circle_diam_dim = any(
                _match_associated_circle_dimension(ent, [(dcx, dcy, dr)], 2.0 * dr, dr, dim_lfac=d_lfac)[0]
                for dcx, dcy, dr in deleted_circles
            )
            if was_circle_diam_dim or (
                (touched_before_p2 and not touches_after_p2) or (touched_before_p3 and not touches_after_p3)
            ):
                msp_after.delete_entity(ent)
                if eh not in hs:
                    hs.append(eh)
                deleted_orphan_handles.append(eh)

    # Also remove inner circular HATCH hole islands whose concentric circle was deleted
    if deleted_circles:
        for ent in msp_after:
            if not ent.is_alive or ent.dxftype() != "HATCH" or len(ent.paths) <= 1:
                continue
            ocs = ent.ocs()
            elev_z = float(ent.dxf.elevation.z) if ent.dxf.hasattr("elevation") else 0.0
            kept_paths = []
            removed_island = False
            for p_idx, path in enumerate(ent.paths):
                if p_idx == 0:
                    kept_paths.append(path)
                    continue
                is_deleted_hole_island = False
                edges = getattr(path, "edges", None)
                if edges is not None and len(edges) == 1 and getattr(edges[0], "EDGE_TYPE", type(edges[0]).__name__) == "ArcEdge":
                    ew = ocs.to_wcs((float(edges[0].center.x), float(edges[0].center.y), elev_z))
                    wcx, wcy = float(ew.x), float(ew.y)
                    er = float(edges[0].radius)
                    if any(hypot(wcx - dcx, wcy - dcy) <= max(0.1, dr * 0.08) and abs(er - dr) <= max(0.1, dr * 0.08) for dcx, dcy, dr in deleted_circles) and not any(
                        hypot(wcx - scx, wcy - scy) <= max(0.1, sr * 0.08) for scx, scy, sr in surviving_circles
                    ):
                        is_deleted_hole_island = True
                else:
                    verts = list(getattr(path, "vertices", ()))
                    if len(verts) >= 2:
                        for dcx, dcy, dr in deleted_circles:
                            oc = ocs.from_wcs((dcx, dcy, 0.0))
                            ocx, ocy = float(oc.x), float(oc.y)
                            if all(abs(hypot(float(v[0]) - ocx, float(v[1]) - ocy) - dr) <= max(0.12, dr * 0.08) for v in verts) and not any(
                                hypot(dcx - scx, dcy - scy) <= max(0.1, sr * 0.08) for scx, scy, sr in surviving_circles
                            ):
                                is_deleted_hole_island = True
                                break
                if is_deleted_hole_island:
                    removed_island = True
                else:
                    kept_paths.append(path)
            if removed_island:
                ent.paths.paths = kept_paths
                hh = str(ent.dxf.handle).upper()
                if hh not in hs:
                    hs.append(hh)
                updated_handles.append(hh)

    return deleted_orphan_handles, updated_handles


def _sync_linear_stretch_neighbors_dims_and_hatches(
    d: ezdxf.document.Drawing,
    *,
    moved_points: list[tuple[tuple[float, float], tuple[float, float]]],
    fixed_points: list[tuple[float, float]],
    stretch_unit: tuple[float, float],
    old_span: float,
    new_span: float,
    hs: list[str],
    stretched_dim_handles_out: list[str],
) -> None:
    """Sync HATCH boundaries and associated linear DIMENSIONs for vertex displacement map `moved_points`."""
    if not moved_points:
        return
    ux, uy = stretch_unit
    pt_tol = 0.25

    def _match_moved(px: float, py: float) -> tuple[float, float] | None:
        for (ox, oy), (nx, ny) in moved_points:
            if hypot(px - ox, py - oy) <= pt_tol:
                return (nx - ox, ny - oy)
        return None

    def _match_fixed(px: float, py: float) -> bool:
        return any(hypot(px - fx, py - fy) <= pt_tol for fx, fy in fixed_points)

    # 1. Sync HATCH vertices/edges at moved points
    for ent in d.modelspace():
        if not ent.is_alive or ent.dxftype() != "HATCH":
            continue
        h_changed = False
        for path in ent.paths:
            edges = getattr(path, "edges", None)
            if edges is not None:
                for edge in edges:
                    if getattr(edge, "EDGE_TYPE", type(edge).__name__) == "LineEdge":
                        ds = _match_moved(float(edge.start.x), float(edge.start.y))
                        if ds is not None:
                            edge.start = (float(edge.start.x) + ds[0], float(edge.start.y) + ds[1])
                            h_changed = True
                        de = _match_moved(float(edge.end.x), float(edge.end.y))
                        if de is not None:
                            edge.end = (float(edge.end.x) + de[0], float(edge.end.y) + de[1])
                            h_changed = True
            else:
                verts = list(getattr(path, "vertices", ()))
                if verts:
                    new_v = []
                    v_mod = False
                    for v in verts:
                        dv = _match_moved(float(v[0]), float(v[1]))
                        if dv is not None:
                            new_v.append((float(v[0]) + dv[0], float(v[1]) + dv[1], float(v[2]) if len(v) >= 3 else 0.0))
                            v_mod = True
                        else:
                            new_v.append(v)
                    if v_mod:
                        path.set_vertices(new_v, is_closed=bool(getattr(path, "is_closed", False)))
                        h_changed = True
        if h_changed:
            hh = str(ent.dxf.handle).upper()
            if hh not in hs:
                hs.append(hh)

    # 2. Sync associated linear DIMENSIONs (`dtype in {0, 1}`)
    primary_delta = (
        moved_points[0][1][0] - moved_points[0][0][0],
        moved_points[0][1][1] - moved_points[0][0][1],
    )
    for ent in d.modelspace():
        if not ent.is_alive or ent.dxftype() != "DIMENSION":
            continue
        dtype = int(ent.dxf.get("dimtype", 0)) & 7
        if dtype not in {0, 1} or not (ent.dxf.hasattr("defpoint2") and ent.dxf.hasattr("defpoint3")):
            continue
        eh = str(ent.dxf.handle).upper()
        p2 = ent.dxf.defpoint2
        p3 = ent.dxf.defpoint3
        p2x, p2y, p2z = float(p2.x), float(p2.y), float(p2.z)
        p3x, p3y, p3z = float(p3.x), float(p3.y), float(p3.z)

        d2 = _match_moved(p2x, p2y)
        d3 = _match_moved(p3x, p3y)

        # Fallback: extension-line origins offset slightly perpendicular to the stretched edge
        if d2 is None and d3 is None and fixed_points and old_span > 1e-6:
            try:
                cur_m = float(ent.get_measurement())
            except Exception:
                cur_m = hypot(p3x - p2x, p3y - p2y)
            if abs(cur_m - old_span) <= max(0.25, old_span * 0.02):
                fx0, fy0 = fixed_points[0]
                ox0, oy0 = moved_points[0][0]
                proj2_f = abs((p2x - fx0) * ux + (p2y - fy0) * uy)
                proj3_m = abs((p3x - ox0) * ux + (p3y - oy0) * uy)
                proj3_f = abs((p3x - fx0) * ux + (p3y - fy0) * uy)
                proj2_m = abs((p2x - ox0) * ux + (p2y - oy0) * uy)
                perp2 = abs(-(p2x - fx0) * uy + (p2y - fy0) * ux)
                max_perp = max(40.0, old_span * 1.2)
                if proj2_f <= pt_tol and proj3_m <= pt_tol and perp2 <= max_perp:
                    d3 = primary_delta
                elif proj3_f <= pt_tol and proj2_m <= pt_tol and perp2 <= max_perp:
                    d2 = primary_delta

        if d2 is None and d3 is None:
            continue

        if d2 is not None and d3 is not None and isclose(d2[0], d3[0], abs_tol=1e-4) and isclose(d2[1], d3[1], abs_tol=1e-4):
            # Perpendicular edge dimension moving rigidly with the translated face
            ent.transform(Matrix44.translate(d2[0], d2[1], 0.0))
            _render_dimension_with_arrow_fallback(d, ent)
            if eh not in hs:
                hs.append(eh)
            continue

        # One endpoint moved (or stretched along `u`): update defpoint2/defpoint3, defpoint, text_midpoint, text, and render!
        d_lfac = resolve_effective_dimlfac(d, ent)
        try:
            old_meas = float(ent.get_measurement())
        except Exception:
            old_meas = old_span

        if d2 is not None and not _match_fixed(p2x, p2y):
            ent.dxf.defpoint2 = (p2x + d2[0], p2y + d2[1], p2z)
            delta_use = d2
        elif d3 is not None and not _match_fixed(p3x, p3y):
            ent.dxf.defpoint3 = (p3x + d3[0], p3y + d3[1], p3z)
            delta_use = d3
        else:
            continue

        if ent.dxf.hasattr("defpoint"):
            dp = ent.dxf.defpoint
            # `defpoint` sits on the dimension line at the `defpoint3` side in DXF linear dims
            if d3 is not None:
                ent.dxf.defpoint = (float(dp.x) + delta_use[0], float(dp.y) + delta_use[1], float(dp.z))
        if ent.dxf.hasattr("text_midpoint"):
            tm = ent.dxf.text_midpoint
            ent.dxf.text_midpoint = (
                float(tm.x) + 0.5 * delta_use[0],
                float(tm.y) + 0.5 * delta_use[1],
                float(tm.z),
            )

        _render_dimension_with_arrow_fallback(d, ent)
        try:
            updated_meas = float(ent.get_measurement())
        except Exception:
            updated_meas = new_span
        cur_txt = str(ent.dxf.get("text", "") or "")
        if cur_txt and cur_txt != "<>":
            ent.dxf.text = _replace_exact_nominal_token(cur_txt, old_meas * d_lfac, updated_meas * d_lfac)
            _render_dimension_with_arrow_fallback(d, ent)

        if eh not in hs:
            hs.append(eh)
        if eh not in stretched_dim_handles_out:
            stretched_dim_handles_out.append(eh)


def _inspect_insert_marquee_leaves(
    doc_obj: ezdxf.document.Drawing,
    ins_ent: Any,
    box: tuple[float, float, float, float],
    *,
    leaf_predicate: Any | None = None,
    depth: int = 0,
) -> tuple[int, int, bool]:
    """Return `(in_box_target_count, preserved_leaf_count, blocked_unsafe)` across recursive INSERT/MINSERT leaves."""
    if depth >= 14:
        return 0, 0, True
    in_cnt = 0
    pres_cnt = 0
    for cell in _iter_insert_cells(ins_ent):
        children = _iter_block_children_wcs_safe(doc_obj, cell)
        if children is None:
            return 0, 0, True
        for ve in children:
            vdt = ve.dxftype()
            if vdt == "INSERT":
                sub_in, sub_pres, sub_blk = _inspect_insert_marquee_leaves(
                    doc_obj,
                    ve,
                    box,
                    leaf_predicate=leaf_predicate,
                    depth=depth + 1,
                )
                if sub_blk:
                    return 0, 0, True
                in_cnt += sub_in
                pres_cnt += sub_pres
            elif vdt in {"ACAD_PROXY_ENTITY", "MESH", "3DSOLID", "BODY", "REGION"}:
                matched_p = _leaf_in_marquee_box(ve, box) and (leaf_predicate is None or bool(leaf_predicate(ve)))
                if matched_p:
                    in_cnt += 1
                else:
                    return 0, 0, True
            else:
                matched_l = _leaf_in_marquee_box(ve, box) and (leaf_predicate is None or bool(leaf_predicate(ve)))
                if matched_l:
                    in_cnt += 1
                else:
                    pres_cnt += 1
    return in_cnt, pres_cnt, False


def execute_nl_region_revision(
    source_dxf: Path,
    output_dir: Path,
    prompt_text: str,
    *,
    region_box: Sequence[float] | None = None,
    candidate_handles: Sequence[str] | None = None,
    confirmed_handles: Sequence[str] | None = None,
    approved_diameter: float | None = None,
    block_edit_mode: str = "ask",
    expected_sha256: str | None = None,
    structured_ir: dict[str, Any] | None = None,
    regression_vault_dir: Path | str | None = None,
    preference_memory_path: Path | str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Compile and execute a natural-language marquee-box revision atomically."""
    src_path = Path(source_dxf).expanduser().absolute()
    current_sha = sha256_file(src_path)
    if expected_sha256 is not None and (not isinstance(expected_sha256, str) or expected_sha256.lower() != current_sha):
        raise RevisionError(
            f"baseline SHA-256 mismatch: expected {str(expected_sha256)[:12]}, got {current_sha[:12]}"
        )

    inv = inventory_drawing(src_path)
    doc = read_dxf_private(src_path)
    if inv["sha256"] != current_sha or sha256_file(src_path) != current_sha:
        raise RevisionError("选取图元期间 baseline_sha256 发生变化，请重新获取基线。")
    doc_units = int(doc.units)
    unit_suffix = f" {_DOC_UNIT_LABEL[doc_units]}" if _DOC_UNIT_LABEL.get(doc_units) else ""
    msp = doc.modelspace()
    by_handle = {str(e.dxf.handle).upper(): e for e in msp}

    box_tuple: tuple[float, float, float, float] | None = None
    if region_box is not None:
        if len(region_box) != 4 or not all(isfinite(float(v)) for v in region_box):
            raise RevisionError("region_box must be 4 finite numbers [xmin, ymin, xmax, ymax]")
        box_tuple = (float(region_box[0]), float(region_box[1]), float(region_box[2]), float(region_box[3]))

    # Resolve candidate entities strictly from confirmed/candidate handles or enclosed marquee region.
    # When `candidate_handles` is explicitly passed (even as `[]`), never fall back to bbox expansion.
    effective_handle_list = confirmed_handles if confirmed_handles is not None else candidate_handles
    selected_handles: list[str] = []
    if effective_handle_list is not None:
        for h in effective_handle_list:
            hu = str(h).strip().upper()
            if hu in by_handle and hu not in selected_handles:
                selected_handles.append(hu)
    elif box_tuple is not None:
        for e in msp:
            hu = str(e.dxf.handle).upper()
            if _entity_within_box(e, box_tuple):
                selected_handles.append(hu)
        if not [h for h in selected_handles if str(by_handle[h].dxf.get("layer", "")).upper() != "FRAME"]:
            for e in msp:
                if e.dxftype() != "INSERT" or str(e.dxf.get("layer", "")).upper() == "FRAME":
                    continue
                hu = str(e.dxf.handle).upper()
                in_leaf_cnt, _, _ = _inspect_insert_marquee_leaves(doc, e, box_tuple)
                has_leaf_in_box = in_leaf_cnt > 0
                if not has_leaf_in_box:
                    try:
                        has_leaf_in_box = any(
                            _circle_within_box(vc, box_tuple) for vc in _iter_virtual_circles_recursive(e)
                        )
                    except Exception:
                        has_leaf_in_box = False
                if has_leaf_in_box and hu not in selected_handles:
                    selected_handles.append(hu)
    else:
        selected_handles = [str(e.dxf.handle).upper() for e in msp]

    prompt_clean = prompt_text.strip()
    non_frame_handles = [
        h for h in selected_handles if str(by_handle[h].dxf.get("layer", "")).upper() != "FRAME"
    ]
    working_handles = non_frame_handles if non_frame_handles else selected_handles

    # ------------------------------------------------------------------
    # 0. Question / Inspection Pin Mode (no mutation)
    # ------------------------------------------------------------------
    if _is_question_only(
        prompt_clean,
        has_structured_ir=(structured_ir is not None),
        has_approved_diameter=(approved_diameter is not None),
    ):
        type_summary: dict[str, int] = {}
        radii: list[float] = []
        texts_found: list[str] = []
        for h in working_handles:
            ent = by_handle[h]
            dt = ent.dxftype()
            type_summary[dt] = type_summary.get(dt, 0) + 1
            if dt in {"CIRCLE", "ARC"}:
                radii.append(round(float(ent.dxf.radius), 4))
            elif dt == "TEXT":
                texts_found.append(str(ent.dxf.get("text", "")))
            elif dt == "INSERT":
                for cell_e in _iter_insert_cells(ent):
                    for ve in cell_e.virtual_entities():
                        if ve.dxftype() == "CIRCLE" and str(ve.dxf.get("layer", "")).upper() != "CENTER":
                            radii.append(round(float(ve.dxf.radius), 4))
                for att in getattr(ent, "attribs", []):
                    texts_found.append(f"{att.dxf.get('tag', '')}:{att.dxf.get('text', '')}")
        parts_desc = [f"{k}×{v}" for k, v in sorted(type_summary.items())]
        extra = ""
        if radii:
            extra += f"；圆孔直径: {', '.join(f'⌀{2*r:g}{unit_suffix}' for r in sorted(set(radii))[:4])}"
        if texts_found:
            extra += f"；文字: {', '.join(texts_found[:3])}"
        q_ast = compile_nl_intent(prompt_clean, doc=doc, doc_units=doc_units, candidate_handles=working_handles)
        return {
            "mode": "question_pin",
            "status": "inspected",
            "prompt": prompt_clean,
            "intent_ast": q_ast.model_dump(mode="json"),
            "baseline_sha256": current_sha,
            "hit_count": len(working_handles),
            "hit_handles": working_handles[:60],
            "summary_zh": f"框选区域共命中 {len(working_handles)} 个图元（{', '.join(parts_desc) or '空'}）{extra}",
        }

    # Unified `RevisionIntentAST` modality/negation/conditional/advisory gate + `$DIMLFAC` unit context
    unit_ctx = UnitContext.from_doc(doc, doc_units=doc_units)
    nl_intent_ast = compile_nl_intent(prompt_clean, doc=doc, doc_units=doc_units, candidate_handles=working_handles)
    active_prompt = nl_intent_ast.affirmative_text
    raw_clauses = [c.strip() for c in re.split(r"[，,；;。!！\n]+", active_prompt) if c.strip()]
    non_meta_clauses = [c for c in raw_clauses if not _SCOPE_META_CLAUSE_RE.search(c)]
    if non_meta_clauses and len(non_meta_clauses) < len(raw_clauses):
        active_prompt = "，".join(non_meta_clauses)
    if not active_prompt and structured_ir is None:
        reasons = ", ".join(dict.fromkeys(r.reason for r in nl_intent_ast.rejected_clauses)) or "NEGATED"
        raise RevisionError(
            f"指令「{prompt_clean}」被模态门禁拦截（{reasons}：含否定/条件/待确认语句），未执行任何几何修改。"
        )

    from cad_skill_core.documents.semantic_parser import resolve_contextual_nl_revision_prompt
    from .dwg_ecosystem import guard_protected_ecosystem_handles, is_dynamic_block_insert

    ctx_kwargs: dict[str, Any] = {"doc_lfac": resolve_document_dimlfac(doc)}
    if "doc_units" in inspect.signature(resolve_contextual_nl_revision_prompt).parameters:
        ctx_kwargs["doc_units"] = doc_units
    active_prompt, working_handles = resolve_contextual_nl_revision_prompt(
        active_prompt,
        working_handles,
        by_handle,
        **ctx_kwargs,
    )
    if effective_handle_list is not None or box_tuple is not None:
        guard_protected_ecosystem_handles(doc, working_handles)

    # Structured IR / Feature Primitives (add hole, bolt circle, chamfer, fillet, mirror)
    compiled_ir = (
        structured_ir
        if structured_ir is not None
        else compile_nl_to_feature_ir(
            active_prompt,
            candidate_handles=working_handles,
            region_box=box_tuple,
        )
    )
    if compiled_ir is not None:
        ir_res = execute_revision_ir(
            src_path,
            output_dir,
            compiled_ir,
            region_box=box_tuple,
            candidate_handles=working_handles,
            expected_sha256=current_sha,
            dry_run=dry_run,
        )
        if nl_intent_ast.rejected_clauses and isinstance(ir_res.get("intent_ast"), dict):
            ir_res["intent_ast"]["rejected_clauses"] = [
                r.model_dump(mode="json") for r in nl_intent_ast.rejected_clauses
            ]
        ir_res["prompt"] = prompt_clean
        return ir_res

    if not working_handles:
        raise RevisionError("框选区域内未命中可修改的 CAD 图元，请重新拉取蓝色虚线框覆盖目标特征。")

    action_clauses = _split_feature_clauses(active_prompt)
    if len(action_clauses) > 1:
        raise RevisionError(
            f"检测到多条未合并的复合修改子句（{action_clauses}），为防止部分子句被静默忽略，请分步执行或使用结构化 IR。"
        )

    out_dir = Path(output_dir).resolve()
    out_dxf = out_dir / "revised.dxf"
    scale_mm = _DOC_UNIT_MM.get(doc_units, 1.0)
    resolved_vault = _resolve_regression_vault(src_path, regression_vault_dir)
    doc_part_family = _infer_doc_part_family(msp, scale_mm, prompt_clean)

    from cad_skill_core.standards.preference_memory import (
        classify_feedback_scope,
        teach_preferences_with_scope_report,
    )

    feedback_scope_info = classify_feedback_scope(prompt_clean)
    if preference_memory_path is not None and feedback_scope_info["scope"] == "project":
        teach_preferences_with_scope_report(
            preference_memory_path,
            prompt_clean,
            part_family=doc_part_family,
            source_drawing=src_path.name,
        )

    # ------------------------------------------------------------------
    # 0b. Hole-Group Callout Style Revision (merge <-> separate PCD)
    # ------------------------------------------------------------------
    wants_merge_hole_pcd = bool(
        re.search(
            r"(?:合并标注|合标|孔组[^\n，,。；;]{0,8}合并|合并[^\n，,。；;]{0,8}孔组"
            r"|(?:孔组|标注|尺寸)[^\n，,。；;]{0,8}均布于|\b(?:merge|combine)\b.*\bpcd\b)",
            active_prompt,
            re.IGNORECASE,
        )
    )
    wants_split_hole_pcd = bool(
        re.search(
            r"(?:(?:分开|单独|另行|拆开)标(?:注)?\s*节圆|节圆\s*(?:分开|单独|另行)标(?:注)?"
            r"|孔组[^\n，,。；;]{0,8}(?:分开|单独)标(?:注)?|\bseparate\b.*\bpcd\b)",
            active_prompt,
            re.IGNORECASE,
        )
    )
    if wants_merge_hole_pcd or wants_split_hole_pcd:
        alive_ents = [e for e in msp if e.is_alive]
        bolt = detect_bolt_circle_summary_mm(alive_ents, scale_mm)
        if bolt is None:
            raise RevisionError("当前图纸中未检测到均布螺栓孔组几何，无法转换孔组节圆标注方式。")

        hole_callout_re = re.compile(
            r"^(?P<cnt>\d+)\s*[×xX*-]\s*[⌀∅ØøΦφ]?\s*(?P<hd>\d+(?:\.\d+)?)"
            r"(?:.*?(?:均布于?|PCD|BCD|节圆)\s*[:：=]?\s*[⌀∅ØøΦφ]?\s*(?P<pcd>\d+(?:\.\d+)?))?",
            re.IGNORECASE,
        )
        hole_dim_ent: Any | None = None
        parsed_cnt = int(bolt["count"])
        parsed_hd: float | None = None
        parsed_pcd: float | None = None

        for ent in alive_ents:
            if ent.dxftype() not in {"DIMENSION", "TEXT", "MTEXT"}:
                continue
            raw_t = (
                str(ent.dxf.get("text", "")).strip()
                if ent.dxftype() in {"DIMENSION", "TEXT"}
                else ent.plain_text().strip()
            )
            m_hc = hole_callout_re.match(raw_t)
            if m_hc:
                hole_dim_ent = ent
                parsed_cnt = int(m_hc.group("cnt"))
                parsed_hd = float(m_hc.group("hd"))
                if m_hc.group("pcd"):
                    parsed_pcd = float(m_hc.group("pcd"))
                break

        if hole_dim_ent is None:
            raise RevisionError("未找到孔组标注图元（如 '6×⌀10'），无法执行孔组标注格式改图。")

        hole_dim_h = str(hole_dim_ent.dxf.handle).upper()
        nom_hd = parsed_hd if parsed_hd is not None else round(bolt["hole_diameter_mm"] / scale_mm, 3)
        ratio = (nom_hd * scale_mm / bolt["hole_diameter_mm"]) if bolt["hole_diameter_mm"] > 1e-6 else 1.0
        est_nom_pcd = round((bolt["pcd_mm"] / scale_mm) * ratio, 3)

        outline_diams_doc = {
            round(2.0 * float(e.dxf.radius), 2)
            for e in alive_ents
            if e.dxftype() == "CIRCLE" and str(e.dxf.get("layer", "")).upper() not in {"CENTER", "FRAME", "DIM"}
        }
        standalone_pcd_hs: list[str] = []
        for ent in alive_ents:
            eh = str(ent.dxf.handle).upper()
            if eh == hole_dim_h or ent.dxftype() != "DIMENSION":
                continue
            nom_v = _extract_standalone_dim_nominal(ent, 1.0)
            spans_pcd = _dim_spans_pitch_geometry(ent, bolt["pcd_mm"], scale_mm, 0.35)
            nom_is_pcd = (
                nom_v is not None
                and abs(nom_v - est_nom_pcd) <= 0.35
                and not any(abs(nom_v - od) <= 0.35 for od in outline_diams_doc)
            )
            if spans_pcd or nom_is_pcd:
                standalone_pcd_hs.append(eh)
                if parsed_pcd is None and nom_v is not None and abs(nom_v - est_nom_pcd) <= 0.5:
                    parsed_pcd = nom_v

        nom_pcd = parsed_pcd if parsed_pcd is not None else est_nom_pcd

        if wants_merge_hole_pcd:
            merged_label = f"{parsed_cnt}×⌀{nom_hd:g} 均布于⌀{nom_pcd:g}"
            touched_merge = [hole_dim_h, *standalone_pcd_hs]

            def _mutate_merge_hole_pcd(d: ezdxf.document.Drawing, hs: list[str]) -> None:
                del hs
                rm_set = set(standalone_pcd_hs)
                for ent in list(d.modelspace()):
                    eh = str(ent.dxf.handle).upper()
                    if eh == hole_dim_h:
                        if ent.dxftype() == "MTEXT":
                            ent.text = merged_label
                        else:
                            ent.dxf.text = merged_label
                            if ent.dxftype() == "DIMENSION":
                                _render_dimension_with_arrow_fallback(d, ent)
                    elif eh in rm_set:
                        d.modelspace().delete_entity(ent)

            return _atomic_doc_mutation(
                src_path=src_path,
                doc=doc,
                out_dxf=out_dxf,
                dry_run=dry_run,
                baseline_sha=current_sha,
                prompt=prompt_clean,
                action="merge_hole_pcd_callout",
                handles=touched_merge,
                mutator=_mutate_merge_hole_pcd,
                post_checks=[NoDuplicatePcdDimensionCheck(), PitchCircleGeometryPreservedCheck()],
                summary_zh=(
                    f"已将孔组标注更新为合并格式「{merged_label}」"
                    + (f"，并移除 {len(standalone_pcd_hs)} 处残留独立节圆标注" if standalone_pcd_hs else "")
                    + "，保留节圆 CENTER 几何"
                ),
                part_family=doc_part_family,
                regression_vault_dir=resolved_vault,
                feedback_scope=feedback_scope_info["scope"],
            )

        sep_label = f"{parsed_cnt}×⌀{nom_hd:g}"
        touched_split = [hole_dim_h]
        cx_doc = bolt["center_mm"][0] / scale_mm
        cy_doc = bolt["center_mm"][1] / scale_mm
        r_pcd_doc = (0.5 * bolt["pcd_mm"]) / scale_mm

        def _mutate_split_hole_pcd(d: ezdxf.document.Drawing, hs: list[str]) -> None:
            for ent in d.modelspace():
                eh = str(ent.dxf.handle).upper()
                if eh == hole_dim_h:
                    if ent.dxftype() == "MTEXT":
                        ent.text = sep_label
                    else:
                        ent.dxf.text = sep_label
                        if ent.dxftype() == "DIMENSION":
                            _render_dimension_with_arrow_fallback(d, ent)
            if not standalone_pcd_hs:
                if "DIM" not in d.layers:
                    d.layers.add("DIM", color=3)
                new_dim = d.modelspace().add_diameter_dim(
                    center=(cx_doc, cy_doc),
                    radius=r_pcd_doc,
                    angle=-35.0,
                    text=f"⌀{nom_pcd:g}",
                    dxfattribs={"layer": "DIM"},
                )
                new_dim.render()
                hs.append(str(new_dim.dimension.dxf.handle).upper())

        return _atomic_doc_mutation(
            src_path=src_path,
            doc=doc,
            out_dxf=out_dxf,
            dry_run=dry_run,
            baseline_sha=current_sha,
            prompt=prompt_clean,
            action="split_hole_pcd_callout",
            handles=touched_split,
            planned_additions=[] if standalone_pcd_hs else [("DIMENSION", "DIM")],
            mutator=_mutate_split_hole_pcd,
            post_checks=[NoDuplicatePcdDimensionCheck(), PitchCircleGeometryPreservedCheck()],
            summary_zh=f"已将孔组标注拆分为「{sep_label}」并独立标出节圆「⌀{nom_pcd:g}」",
            part_family=doc_part_family,
            regression_vault_dir=resolved_vault,
            feedback_scope=feedback_scope_info["scope"],
        )

    # ------------------------------------------------------------------
    # 1. Delete / Remove Entities (only on affirmative active_prompt!)
    # ------------------------------------------------------------------
    if _DELETE_VERB_RE.search(active_prompt):
        targets = list(working_handles)
        pl = active_prompt.lower()
        if any(k in pl for k in ("虚线", "隐藏", "hidden")):
            targets = [h for h in targets if str(by_handle[h].dxf.get("layer", "")).upper() == "HIDDEN"]
        elif any(k in pl for k in ("中心线", "点画线", "center")):
            targets = [h for h in targets if str(by_handle[h].dxf.get("layer", "")).upper() == "CENTER"]
        elif any(k in pl for k in ("剖面", "填充", "hatch")):
            targets = [
                h for h in targets
                if by_handle[h].dxftype() == "HATCH" or str(by_handle[h].dxf.get("layer", "")).upper() == "HATCH"
            ]
        elif any(k in pl for k in ("孔", "圆", "circle", "hole")):
            direct_cir_targets = [
                h for h in targets
                if by_handle[h].dxftype() in {"CIRCLE", "ARC"} and str(by_handle[h].dxf.get("layer", "")).upper() != "CENTER"
            ]
            if direct_cir_targets:
                targets = direct_cir_targets
            else:
                targets = [
                    h for h in targets
                    if by_handle[h].dxftype() == "INSERT" and bool(_iter_virtual_circles_recursive(by_handle[h]))
                ]
        elif any(k in pl for k in ("标注", "尺寸", "粗糙度", "公差", "基准", "符号", "dim")):
            targets = [
                h for h in targets
                if by_handle[h].dxftype() in {"DIMENSION", "LEADER", "MULTILEADER"}
                or str(by_handle[h].dxf.get("layer", "")).upper() == "DIM"
                or (by_handle[h].dxftype() in {"TEXT", "MTEXT"} and any(s in str(by_handle[h].dxf.get("text", "")) for s in ("Ra", "⌀", "0.", "A", "B")))
            ]
        elif any(k in pl for k in ("文字", "文本", "text")):
            targets = [h for h in targets if by_handle[h].dxftype() in {"TEXT", "MTEXT"}]
        elif any(k in pl for k in ("直线", "线段", "line")):
            targets = [h for h in targets if by_handle[h].dxftype() == "LINE"]

        if not targets:
            raise RevisionError(f"框选区域内未找到符合指令「{prompt_clean}」的目标图元。")

        guard_protected_ecosystem_handles(doc, targets)

        def _leaf_matches_del_filter(ve: Any) -> bool:
            vdt = ve.dxftype()
            vlyr = str(ve.dxf.get("layer", "")).upper()
            if any(k in pl for k in ("虚线", "隐藏", "hidden")):
                return vlyr == "HIDDEN"
            if any(k in pl for k in ("中心线", "点画线", "center")):
                return vlyr == "CENTER"
            if any(k in pl for k in ("剖面", "填充", "hatch")):
                return vdt == "HATCH" or vlyr == "HATCH"
            if any(k in pl for k in ("孔", "圆", "circle", "hole")):
                return vdt in {"CIRCLE", "ARC"} and vlyr != "CENTER"
            if any(k in pl for k in ("标注", "尺寸", "粗糙度", "公差", "基准", "符号", "dim")):
                return (
                    vdt in {"DIMENSION", "LEADER", "MULTILEADER"}
                    or vlyr == "DIM"
                    or (vdt in {"TEXT", "MTEXT"} and any(s in str(ve.dxf.get("text", "")) for s in ("Ra", "⌀", "0.", "A", "B")))
                )
            if any(k in pl for k in ("文字", "文本", "text")):
                return vdt in {"TEXT", "MTEXT"}
            if any(k in pl for k in ("直线", "线段", "line")):
                return vdt == "LINE"
            return True

        def _inspect_insert_marquee_del(
            doc_obj: ezdxf.document.Drawing,
            ins_ent: Any,
            box: tuple[float, float, float, float],
            depth: int = 0,
        ) -> tuple[int, int, bool]:
            return _inspect_insert_marquee_leaves(
                doc_obj,
                ins_ent,
                box,
                leaf_predicate=_leaf_matches_del_filter,
                depth=depth,
            )

        has_partial_minsert_del = False
        if box_tuple is not None:
            filtered_targets: list[str] = []
            for h in targets:
                ent_t = by_handle[h]
                if ent_t.dxftype() == "INSERT":
                    in_c, pres_c, unsafe_b = _inspect_insert_marquee_del(doc, ent_t, box_tuple)
                    if unsafe_b:
                        raise RevisionError(
                            f"块实例 #{h} 含超深嵌套或不可无损拆解的外部/代理对象，为保护选区框外几何已停止删除操作。"
                        )
                    if in_c == 0:
                        continue
                    filtered_targets.append(h)
                    if pres_c > 0 or _is_array_insert(ent_t):
                        has_partial_minsert_del = True
                else:
                    filtered_targets.append(h)
            targets = filtered_targets
            if not targets:
                raise RevisionError(f"框选区域内未找到可单独删除的目标图元（指令：「{prompt_clean}」）。")

        preserved_del_count = 0
        deleted_orphan_dims_out: list[str] = []

        def _decompose_and_delete_insert(
            d_obj: ezdxf.document.Drawing,
            msp_obj: Any,
            ins_ent: Any,
            hs: list[str],
            depth: int = 0,
        ) -> None:
            nonlocal preserved_del_count
            assert box_tuple is not None
            if depth >= 14:
                raise RevisionError("块嵌套层级超过安全上限，已中止删除以保护框外几何")
            if _is_array_insert(ins_ent):
                cells = _iter_insert_cells(ins_ent)
                matched_any = False
                for c_ins in cells:
                    c_in, c_pres, c_blk = _inspect_insert_marquee_del(d_obj, c_ins, box_tuple, depth + 1)
                    if c_blk:
                        raise RevisionError("阵列单元包含不可无损拆解的嵌套对象，已中止删除")
                    if c_in == 0:
                        kept_ins = _materialize_insert_cell(msp_obj, ins_ent, c_ins)
                        kept_h = str(kept_ins.dxf.handle).upper()
                        if kept_h not in hs:
                            hs.append(kept_h)
                        preserved_del_count += 1
                    elif c_pres == 0:
                        matched_any = True
                    else:
                        matched_any = True
                        partial_ins = _materialize_insert_cell(msp_obj, ins_ent, c_ins)
                        partial_h = str(partial_ins.dxf.handle).upper()
                        if partial_h not in hs:
                            hs.append(partial_h)
                        _decompose_and_delete_insert(d_obj, msp_obj, partial_ins, hs, depth + 1)
                if not matched_any:
                    raise RevisionError("阵列块实例在选区内未发现可删除单元")
                msp_obj.delete_entity(ins_ent)
                return

            n_in, n_pres, n_blk = _inspect_insert_marquee_del(d_obj, ins_ent, box_tuple, depth)
            if n_blk:
                raise RevisionError("嵌套块包含不可无损拆解的对象，已中止删除")
            if n_in == 0:
                preserved_del_count += 1
                return
            if n_pres == 0:
                msp_obj.delete_entity(ins_ent)
                return

            # Normal INSERT straddling marquee box: explode one level safely
            exploded_children = _explode_insert_one_level_safe(d_obj, msp_obj, ins_ent)
            for ch_ent in exploded_children:
                ch_h = str(ch_ent.dxf.handle).upper()
                if ch_h not in hs:
                    hs.append(ch_h)
                if ch_ent.dxftype() == "INSERT":
                    _decompose_and_delete_insert(d_obj, msp_obj, ch_ent, hs, depth + 1)
                elif _leaf_in_marquee_box(ch_ent, box_tuple) and _leaf_matches_del_filter(ch_ent):
                    msp_obj.delete_entity(ch_ent)
                else:
                    preserved_del_count += 1

        def _mutate_delete_entities(d: ezdxf.document.Drawing, hs: list[str]) -> None:
            nonlocal preserved_del_count
            preserved_del_count = 0
            deleted_orphan_dims_out.clear()
            target_set = {h.upper() for h in targets}
            msp_d = d.modelspace()
            for ent in list(msp_d):
                eh = str(ent.dxf.handle).upper()
                if eh not in target_set:
                    continue
                if box_tuple is not None and ent.dxftype() == "INSERT" and has_partial_minsert_del:
                    _decompose_and_delete_insert(d, msp_d, ent, hs, depth=0)
                else:
                    msp_d.delete_entity(ent)
            orphan_del_hs, _ = _cleanup_orphan_dims_and_hatch_after_delete(doc, d, hs)
            deleted_orphan_dims_out.extend(orphan_del_hs)

        probe_del_doc = deepcopy(doc)
        probe_del_hs = list(targets)
        _mutate_delete_entities(probe_del_doc, probe_del_hs)
        absent_check_hs = list(
            dict.fromkeys(
                [
                    *([] if has_partial_minsert_del else targets),
                    *deleted_orphan_dims_out,
                ]
            )
        )
        if not absent_check_hs and has_partial_minsert_del:
            # Original straddling INSERT handle itself is exploded/deleted
            absent_check_hs = [
                h for h in targets if not any(str(e.dxf.handle).upper() == h for e in probe_del_doc.modelspace())
            ]
        del_post_checks: list[PostConditionSpec] = (
            [HandlesAbsentCheck(handles=absent_check_hs)] if absent_check_hs else []
        )
        if box_tuple is not None:
            del_post_checks.append(OutsideRegionGeometryPreservedCheck(region_box=box_tuple))

        del_mut_res = _atomic_doc_mutation(
            src_path=src_path,
            doc=doc,
            out_dxf=out_dxf,
            dry_run=dry_run,
            baseline_sha=current_sha,
            prompt=prompt_clean,
            action="delete_entities",
            handles=list(targets),
            dependencies=[h for h in probe_del_hs if h in by_handle],
            planned_additions=_probe_additions(doc, probe_del_doc, probe_del_hs),
            mutator=_mutate_delete_entities,
            post_checks=del_post_checks,
            summary_zh=(
                f"已精准删除框内 {len(targets)} 个目标图元"
                + (f"，并自动清理 {len(deleted_orphan_dims_out)} 处悬空孤儿标注" if deleted_orphan_dims_out else "")
                + ("（框外嵌套/阵列图元保持原样）" if has_partial_minsert_del else "")
            ),
            part_family=doc_part_family,
            regression_vault_dir=resolved_vault,
            feedback_scope=feedback_scope_info["scope"],
        )
        del_mut_res["region_box"] = list(box_tuple) if box_tuple is not None else None
        del_mut_res["enforce_region_box_preservation"] = box_tuple is not None
        return del_mut_res

    # ------------------------------------------------------------------
    # 2. Move / Offset Entities ("往右移 15" / "向上平移 25.4 mm" / "move right 15")
    # ------------------------------------------------------------------
    m_move = re.search(
        rf"(?:往|向)?\s*(?P<dir>左|右|上|下|\bleft\b|\bright\b|\bup\b|\bdown\b)\s*(?:平移|移动|移|偏(?:移)?|\b(?:move|shift|translate|offset)\b)\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{_UNIT_TOKEN_PATTERN})?",
        active_prompt,
        re.IGNORECASE,
    ) or re.search(
        rf"(?:平移|移动|偏移|\b(?:move|shift|translate|offset)\b)\s*(?:往|向|to(?:\s+the)?)?\s*(?P<dir>左|右|上|下|\bleft\b|\bright\b|\bup\b|\bdown\b)\s*(?:by\s+)?(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{_UNIT_TOKEN_PATTERN})?",
        active_prompt,
        re.IGNORECASE,
    )
    if m_move:
        d_tok = m_move.group("dir").lower()
        dist = unit_ctx.scale_to_model(float(m_move.group("val")), m_move.group("unit"))
        dx = -dist if d_tok in {"左", "left"} else (dist if d_tok in {"右", "right"} else 0.0)
        dy = dist if d_tok in {"上", "up"} else (-dist if d_tok in {"下", "down"} else 0.0)
        mat = Matrix44.translate(dx, dy, 0.0)
        guard_protected_ecosystem_handles(doc, working_handles)

        move_targets = list(working_handles)
        has_partial_insert_move = False
        if box_tuple is not None:
            filtered_move_targets: list[str] = []
            for h in move_targets:
                ent_m = by_handle[h]
                if ent_m.dxftype() == "INSERT":
                    in_m, pres_m, unsafe_m = _inspect_insert_marquee_leaves(doc, ent_m, box_tuple)
                    if unsafe_m:
                        raise RevisionError(
                            f"块实例 #{h} 含超深嵌套或不可无损拆解的外部/代理对象，为保护选区框外几何已停止平移操作。"
                        )
                    if in_m == 0:
                        continue
                    filtered_move_targets.append(h)
                    if pres_m > 0 or _is_array_insert(ent_m):
                        has_partial_insert_move = True
                elif _leaf_in_marquee_box(ent_m, box_tuple) or effective_handle_list is not None:
                    filtered_move_targets.append(h)
            move_targets = filtered_move_targets
            if not move_targets:
                raise RevisionError(f"框选区域内未找到可单独平移的目标图元（指令：「{prompt_clean}」）。")

        if not has_partial_insert_move:
            direct_mv_checks: list[PostConditionSpec] = [
                HandlesTranslatedCheck(handles=move_targets, dx=dx, dy=dy),
            ]
            if box_tuple is not None:
                direct_mv_checks.append(
                    OutsideRegionGeometryPreservedCheck(
                        region_box=box_tuple,
                        allowed_translate_mm=(dx * scale_mm, dy * scale_mm),
                    )
                )
            mv_res = _atomic_doc_mutation(
                src_path=src_path,
                doc=doc,
                out_dxf=out_dxf,
                dry_run=dry_run,
                baseline_sha=current_sha,
                prompt=prompt_clean,
                action="translate_entities",
                handles=move_targets,
                mutator=lambda d, hs: [e.transform(mat) for e in d.modelspace() if str(e.dxf.handle).upper() in set(hs)],
                post_checks=direct_mv_checks,
                summary_zh=f"已将框内 {len(move_targets)} 个图元平移 ({dx:+g}, {dy:+g}){unit_suffix}",
                part_family=doc_part_family,
                regression_vault_dir=resolved_vault,
                feedback_scope=feedback_scope_info["scope"],
            )
            mv_res["region_box"] = list(box_tuple) if box_tuple is not None else None
            mv_res["enforce_region_box_preservation"] = box_tuple is not None
            if box_tuple is not None:
                mv_res["region_translate_mm"] = [dx * scale_mm, dy * scale_mm]
            return mv_res

        moved_handles_out: list[str] = []
        moved_anchors_out: dict[str, tuple[float, float]] = {}
        kept_handles_out: list[str] = []
        kept_anchors_out: dict[str, tuple[float, float]] = {}
        split_orig_handles_out: list[str] = []

        def _record_moved_ent(ent_obj: Any, hs: list[str], pre_anchor: tuple[float, float] | None = None) -> None:
            anc = pre_anchor if pre_anchor is not None else _entity_anchor_xy(ent_obj)
            ent_obj.transform(mat)
            mh = str(ent_obj.dxf.handle).upper()
            if mh not in hs:
                hs.append(mh)
            moved_handles_out.append(mh)
            if anc is not None:
                moved_anchors_out[mh] = anc

        def _record_kept_ent(ent_obj: Any, hs: list[str]) -> None:
            kh = str(ent_obj.dxf.handle).upper()
            if kh not in hs:
                hs.append(kh)
            kept_handles_out.append(kh)
            anc = _entity_anchor_xy(ent_obj)
            if anc is not None:
                kept_anchors_out[kh] = anc

        def _decompose_and_translate_insert(
            d_obj: ezdxf.document.Drawing,
            msp_obj: Any,
            ins_ent: Any,
            hs: list[str],
            depth: int = 0,
        ) -> None:
            assert box_tuple is not None
            if depth >= 14:
                raise RevisionError("块嵌套层级超过安全上限，已中止平移以保护框外几何")
            eh_cur = str(ins_ent.dxf.handle).upper()
            if _is_array_insert(ins_ent):
                cells = _iter_insert_cells(ins_ent)
                matched_any = False
                for c_ins in cells:
                    c_in, c_pres, c_blk = _inspect_insert_marquee_leaves(d_obj, c_ins, box_tuple, depth=depth + 1)
                    if c_blk:
                        raise RevisionError("阵列单元包含不可无损拆解的嵌套对象，已中止平移")
                    if c_in == 0:
                        kept_ins = _materialize_insert_cell(msp_obj, ins_ent, c_ins)
                        _record_kept_ent(kept_ins, hs)
                    elif c_pres == 0:
                        matched_any = True
                        mat_ins = _materialize_insert_cell(msp_obj, ins_ent, c_ins)
                        _record_moved_ent(mat_ins, hs)
                    else:
                        matched_any = True
                        partial_ins = _materialize_insert_cell(msp_obj, ins_ent, c_ins)
                        ph = str(partial_ins.dxf.handle).upper()
                        if ph not in hs:
                            hs.append(ph)
                        _decompose_and_translate_insert(d_obj, msp_obj, partial_ins, hs, depth + 1)
                if not matched_any:
                    raise RevisionError(f"阵列块实例 #{eh_cur} 在选区内未发现可平移单元")
                if depth == 0:
                    split_orig_handles_out.append(eh_cur)
                msp_obj.delete_entity(ins_ent)
                return

            n_in, n_pres, n_blk = _inspect_insert_marquee_leaves(d_obj, ins_ent, box_tuple, depth=depth)
            if n_blk:
                raise RevisionError("嵌套块包含不可无损拆解的对象，已中止平移")
            if n_in == 0:
                _record_kept_ent(ins_ent, hs)
                return
            if n_pres == 0:
                _record_moved_ent(ins_ent, hs)
                return

            if depth == 0:
                split_orig_handles_out.append(eh_cur)
            exploded_children = _explode_insert_one_level_safe(d_obj, msp_obj, ins_ent)
            for ch_ent in exploded_children:
                ch_h = str(ch_ent.dxf.handle).upper()
                if ch_h not in hs:
                    hs.append(ch_h)
                if ch_ent.dxftype() == "INSERT":
                    _decompose_and_translate_insert(d_obj, msp_obj, ch_ent, hs, depth + 1)
                elif _leaf_in_marquee_box(ch_ent, box_tuple):
                    _record_moved_ent(ch_ent, hs)
                else:
                    _record_kept_ent(ch_ent, hs)

        def _mutate_translate_with_minsert(d: ezdxf.document.Drawing, hs: list[str]) -> None:
            moved_handles_out.clear()
            moved_anchors_out.clear()
            kept_handles_out.clear()
            kept_anchors_out.clear()
            split_orig_handles_out.clear()
            target_set = {h.upper() for h in move_targets}
            msp_d = d.modelspace()
            for ent in list(msp_d):
                eh = str(ent.dxf.handle).upper()
                if eh not in target_set:
                    continue
                if box_tuple is not None and ent.dxftype() == "INSERT":
                    _decompose_and_translate_insert(d, msp_d, ent, hs, depth=0)
                    continue
                _record_moved_ent(ent, hs)

        probe_mv_doc = deepcopy(doc)
        probe_mv_hs = list(move_targets)
        _mutate_translate_with_minsert(probe_mv_doc, probe_mv_hs)
        mv_checks: list[PostConditionSpec] = []
        if moved_handles_out:
            mv_checks.append(
                HandlesTranslatedCheck(
                    handles=list(moved_handles_out),
                    dx=dx,
                    dy=dy,
                    baseline_anchors=dict(moved_anchors_out) if moved_anchors_out else None,
                )
            )
        if kept_handles_out:
            mv_checks.append(
                HandlesTranslatedCheck(
                    handles=list(kept_handles_out),
                    dx=0.0,
                    dy=0.0,
                    baseline_anchors=dict(kept_anchors_out),
                    label="保留的框外嵌套/阵列单元零位移核验",
                )
            )
        if split_orig_handles_out:
            mv_checks.append(HandlesAbsentCheck(handles=list(split_orig_handles_out)))
        if box_tuple is not None:
            mv_checks.append(
                OutsideRegionGeometryPreservedCheck(
                    region_box=box_tuple,
                    allowed_translate_mm=(dx * scale_mm, dy * scale_mm),
                )
            )

        mv_decomp_res = _atomic_doc_mutation(
            src_path=src_path,
            doc=doc,
            out_dxf=out_dxf,
            dry_run=dry_run,
            baseline_sha=current_sha,
            prompt=prompt_clean,
            action="translate_entities",
            handles=list(move_targets),
            planned_additions=_probe_additions(doc, probe_mv_doc, probe_mv_hs),
            mutator=_mutate_translate_with_minsert,
            post_checks=mv_checks,
            summary_zh=f"已将框内 {len(moved_handles_out)} 个图元/嵌套实例平移 ({dx:+g}, {dy:+g}){unit_suffix}（其余 {len(kept_handles_out)} 处框外单元保持原样）",
            part_family=doc_part_family,
            regression_vault_dir=resolved_vault,
            feedback_scope=feedback_scope_info["scope"],
        )
        mv_decomp_res["region_box"] = list(box_tuple) if box_tuple is not None else None
        mv_decomp_res["enforce_region_box_preservation"] = box_tuple is not None
        if box_tuple is not None:
            mv_decomp_res["region_translate_mm"] = [dx * scale_mm, dy * scale_mm]
        return mv_decomp_res

    # ------------------------------------------------------------------
    # 2b. Leader / Callout Side Repositioning ("这张法兰的引线改到左边" / "引线放右边")
    # ------------------------------------------------------------------
    has_leader_kw = bool(re.search(r"引线|引出线|标注引出|\bleader\b", active_prompt, re.IGNORECASE))
    wants_leader_left = has_leader_kw and bool(
        re.search(r"(?:左侧|左边侧?|左置|放左|改到左|移到左|\bleft\b)", active_prompt, re.IGNORECASE)
    )
    wants_leader_right = has_leader_kw and bool(
        re.search(r"(?:右侧|右边侧?|右置|放右|改到右|移到右|\bright\b)", active_prompt, re.IGNORECASE)
    )
    if wants_leader_left or wants_leader_right:
        target_side: str = "left" if wants_leader_left else "right"
        alive_ents_l = [e for e in msp if e.is_alive]
        cxs = _cluster_outline_x_centers(alive_ents_l)
        if not cxs:
            raise RevisionError("未找到轮廓几何中心，无法判定引线左右侧位置。")

        leader_targets = [
            h
            for h in working_handles
            if by_handle[h].dxftype() == "LEADER"
            or (
                by_handle[h].dxftype() == "DIMENSION"
                and (int(by_handle[h].dxf.get("dimtype", 0)) & 7) in {3, 4}
            )
        ]
        if not leader_targets:
            raise RevisionError("选区内未找到可调整左右侧向的引线或径向/直径标注图元。")

        def _mutate_leader_side(d: ezdxf.document.Drawing, hs: Sequence[str]) -> None:
            target_set = {h.upper() for h in hs}
            for ent in d.modelspace():
                eh = str(ent.dxf.handle).upper()
                if eh not in target_set:
                    continue
                dt = ent.dxftype()
                if dt == "LEADER":
                    verts = [(float(vx), float(vy)) for vx, vy, *_ in ent.vertices]
                    if not verts:
                        continue
                    rcx = min(cxs, key=lambda c: abs(verts[0][0] - c))
                    is_right = verts[-1][0] >= rcx
                    if (target_side == "left" and is_right) or (target_side == "right" and not is_right):
                        ent.set_vertices([(2.0 * rcx - vx, vy) for vx, vy in verts])
                elif dt == "DIMENSION":
                    dtype = int(ent.dxf.get("dimtype", 0)) & 7
                    if dtype not in {3, 4} or not ent.dxf.hasattr("text_midpoint"):
                        continue
                    tm = ent.dxf.text_midpoint
                    anchor_x = float(tm.x)
                    if dtype == 3 and ent.dxf.hasattr("defpoint") and ent.dxf.hasattr("defpoint4"):
                        anchor_x = 0.5 * (float(ent.dxf.defpoint.x) + float(ent.dxf.defpoint4.x))
                    elif dtype == 4 and ent.dxf.hasattr("defpoint"):
                        anchor_x = float(ent.dxf.defpoint.x)
                    rcx = min(cxs, key=lambda c: abs(anchor_x - c))
                    is_right = float(tm.x) >= rcx
                    if (target_side == "left" and is_right) or (target_side == "right" and not is_right):
                        new_tmx = 2.0 * rcx - float(tm.x)
                        old_tmy, old_tmz = float(tm.y), float(tm.z)
                        for attr in ("defpoint", "defpoint4"):
                            if ent.dxf.hasattr(attr):
                                pt = getattr(ent.dxf, attr)
                                setattr(ent.dxf, attr, (2.0 * rcx - float(pt.x), float(pt.y), float(pt.z)))
                        _render_dimension_with_arrow_fallback(d, ent)
                        ent.dxf.text_midpoint = (new_tmx, old_tmy, old_tmz)

        return _atomic_doc_mutation(
            src_path=src_path,
            doc=doc,
            out_dxf=out_dxf,
            dry_run=dry_run,
            baseline_sha=current_sha,
            prompt=prompt_clean,
            action="reposition_leader_side",
            handles=leader_targets,
            mutator=_mutate_leader_side,
            post_checks=[LeaderSideMatchesCheck(expected_side=target_side, handles=leader_targets)],  # type: ignore[arg-type]
            summary_zh=f"已将 {len(leader_targets)} 处引线/径向标注调整至视图轮廓{'左' if target_side == 'left' else '右'}侧（仅限当前修订记录）",
            part_family=doc_part_family,
            regression_vault_dir=resolved_vault,
            feedback_scope=feedback_scope_info["scope"],
        )

    # ------------------------------------------------------------------
    # Property-First Classification: Linear Span vs Circle Diameter/Radius
    # ------------------------------------------------------------------
    has_linear_prop = bool(_LINEAR_PROP_RE.search(active_prompt))
    has_text_prop = bool(
        re.search(r"(?:材料|材质|文字|文本|标题|图名|粗糙度|技术要求|热处理|表面处理|\bmaterial\b|\btext\b|\btitle\b)", active_prompt, re.IGNORECASE)
    )
    has_circle_prop = bool(_CIRCLE_PROP_RE.search(active_prompt)) or (approved_diameter is not None)
    unquoted_active_prompt = unwrap_quoted_numbers(active_prompt)
    m_num = (
        None
        if (has_text_prop and not has_circle_prop and not has_linear_prop)
        else (
            _POST_VERB_NUM_WITH_UNIT_RE.search(unquoted_active_prompt)
            or _DIAM_SYMBOL_NUM_WITH_UNIT_RE.search(unquoted_active_prompt)
            or _NUM_WITH_UNIT_RE.search(unquoted_active_prompt)
        )
    )

    def _execute_linear_or_span() -> dict[str, Any]:
        assert m_num is not None
        new_span = unit_ctx.scale_to_model(float(m_num.group("val")), m_num.group("unit"))
        raw_nom_span = round(unit_ctx.model_to_nominal(new_span), 4)
        if new_span <= 0:
            raise RevisionError("目标长度/跨度必须大于 0")
        lines_in_box = [
            h for h in working_handles
            if by_handle[h].dxftype() == "LINE"
            and str(by_handle[h].dxf.get("layer", "")).upper() not in {"CENTER", "HATCH", "DIM"}
        ]
        polys_in_box = [
            h for h in working_handles
            if by_handle[h].dxftype() == "LWPOLYLINE"
            and str(by_handle[h].dxf.get("layer", "")).upper() not in {"CENTER", "HATCH", "DIM"}
        ]
        prefer_line = any(k in active_prompt.lower() for k in ("线长", "直线", "线段", "line"))
        if prefer_line and lines_in_box:
            polys_in_box = []
        if polys_in_box:
            poly_h = polys_in_box[0]
            guard_protected_ecosystem_handles(doc, [poly_h])
            axis = "y" if any(k in active_prompt.lower() for k in ("高", "竖", "height")) else "x"
            stretched_poly_dims: list[str] = []

            def _mutate_poly_span(d: ezdxf.document.Drawing, hs: list[str]) -> None:
                stretched_poly_dims.clear()
                poly_ent = next((e for e in d.modelspace() if str(e.dxf.handle).upper() == poly_h), None)
                if poly_ent is None or poly_ent.dxftype() != "LWPOLYLINE":
                    raise RevisionError(f"未找到目标多段线轮廓 #{poly_h}")
                rows = list(poly_ent.get_points("xyseb"))
                if len(rows) < 2:
                    raise RevisionError(f"多段线 #{poly_h} 顶点不足")
                coord_i = 0 if axis == "x" else 1
                coords = [float(r[coord_i]) for r in rows]
                lo_c, hi_c = min(coords), max(coords)
                old_sp = hi_c - lo_c
                if old_sp <= 1e-9:
                    raise RevisionError(f"多段线 #{poly_h} 在 {axis.upper()} 向跨度为 0，无法拉伸")
                d_sp = new_span - old_sp
                edge_tol = max(1e-4, old_sp * 1e-5)
                moved_pts: list[tuple[tuple[float, float], tuple[float, float]]] = []
                fixed_pts: list[tuple[float, float]] = []
                new_rows = []
                for rx, ry, sw, ew, blg in rows:
                    fx, fy = float(rx), float(ry)
                    c_val = fx if axis == "x" else fy
                    if abs(c_val - hi_c) <= edge_tol:
                        nx = fx + d_sp if axis == "x" else fx
                        ny = fy if axis == "x" else fy + d_sp
                        moved_pts.append(((fx, fy), (nx, ny)))
                        new_rows.append((nx, ny, sw, ew, blg))
                    else:
                        if abs(c_val - lo_c) <= edge_tol:
                            fixed_pts.append((fx, fy))
                        new_rows.append((fx, fy, sw, ew, blg))
                poly_ent.set_points(new_rows, format="xyseb")
                _sync_linear_stretch_neighbors_dims_and_hatches(
                    d,
                    moved_points=moved_pts,
                    fixed_points=fixed_pts,
                    stretch_unit=(1.0, 0.0) if axis == "x" else (0.0, 1.0),
                    old_span=old_sp,
                    new_span=new_span,
                    hs=hs,
                    stretched_dim_handles_out=stretched_poly_dims,
                )

            probe_p_doc = deepcopy(doc)
            probe_p_hs = [poly_h]
            _mutate_poly_span(probe_p_doc, probe_p_hs)
            poly_checks: list[PostConditionSpec] = [
                LinearSpanEqualsCheck(
                    handles=[poly_h],
                    length=new_span,
                    axis="vertical" if axis == "y" else "horizontal",
                ),
                *[DimensionMeasurementCheck(handle=dh, measurement=new_span) for dh in stretched_poly_dims],
            ]
            return _atomic_doc_mutation(
                src_path=src_path,
                doc=doc,
                out_dxf=out_dxf,
                dry_run=dry_run,
                baseline_sha=current_sha,
                prompt=prompt_clean,
                action="resize_fixed_edge",
                handles=list(probe_p_hs),
                mutator=_mutate_poly_span,
                post_checks=poly_checks,
                summary_zh=(
                    f"已将轮廓 #{poly_h} 的 {axis.upper()} 向跨度调整为 {raw_nom_span:g}{unit_suffix}"
                    + (f"，并同步更新 {len(stretched_poly_dims)} 处关联标注" if stretched_poly_dims else "")
                ),
                part_family=doc_part_family,
                regression_vault_dir=resolved_vault,
                feedback_scope=feedback_scope_info["scope"],
            )
        if lines_in_box:
            wants_vert = any(k in active_prompt.lower() for k in ("高", "竖", "height"))
            wants_horiz = any(k in active_prompt.lower() for k in ("宽", "长", "底板长", "底板宽", "板宽", "width", "length"))
            cand_lines = list(lines_in_box)
            if len(cand_lines) > 1:
                if wants_vert:
                    v_cands = [
                        h
                        for h in cand_lines
                        if abs(float(by_handle[h].dxf.end.y) - float(by_handle[h].dxf.start.y))
                        > abs(float(by_handle[h].dxf.end.x) - float(by_handle[h].dxf.start.x))
                    ]
                    if v_cands:
                        cand_lines = v_cands
                elif wants_horiz:
                    h_cands = [
                        h
                        for h in cand_lines
                        if abs(float(by_handle[h].dxf.end.x) - float(by_handle[h].dxf.start.x))
                        >= abs(float(by_handle[h].dxf.end.y) - float(by_handle[h].dxf.start.y))
                    ]
                    if h_cands:
                        cand_lines = h_cands
                # Prefer a candidate line that already carries a linear DIMENSION on its endpoints
                dim_anchored_line = None
                for lh in cand_lines:
                    ls, le = by_handle[lh].dxf.start, by_handle[lh].dxf.end
                    lsx, lsy = float(ls.x), float(ls.y)
                    lex, ley = float(le.x), float(le.y)
                    for de in msp.query("DIMENSION"):
                        if (int(de.dxf.get("dimtype", 0)) & 7) in {0, 1} and de.dxf.hasattr("defpoint2") and de.dxf.hasattr("defpoint3"):
                            dp2, dp3 = de.dxf.defpoint2, de.dxf.defpoint3
                            if (
                                hypot(float(dp2.x) - lsx, float(dp2.y) - lsy) <= 0.35
                                and hypot(float(dp3.x) - lex, float(dp3.y) - ley) <= 0.35
                            ) or (
                                hypot(float(dp2.x) - lex, float(dp2.y) - ley) <= 0.35
                                and hypot(float(dp3.x) - lsx, float(dp3.y) - lsy) <= 0.35
                            ):
                                dim_anchored_line = lh
                                break
                    if dim_anchored_line is not None:
                        break
                line_h = dim_anchored_line if dim_anchored_line is not None else cand_lines[0]
            else:
                line_h = cand_lines[0]

            guard_protected_ecosystem_handles(doc, [line_h])
            stretched_line_dims: list[str] = []

            def _mutate_line_length(d: ezdxf.document.Drawing, hs: list[str]) -> None:
                stretched_line_dims.clear()
                msp_d = d.modelspace()
                ln = next((e for e in msp_d if str(e.dxf.handle).upper() == line_h), None)
                if ln is None or ln.dxftype() != "LINE":
                    raise RevisionError(f"未找到目标直线 #{line_h}")
                sx, sy, sz = float(ln.dxf.start.x), float(ln.dxf.start.y), float(ln.dxf.start.z)
                ex, ey, ez = float(ln.dxf.end.x), float(ln.dxf.end.y), float(ln.dxf.end.z)
                old_len = hypot(ex - sx, ey - sy)
                if old_len <= 1e-9:
                    raise RevisionError(f"直线 #{line_h} 长度为 0，无法重设长度")

                # When marquee selected multiple contour lines and the chosen edge runs backwards, fix min-coord end
                move_start = False
                if len(lines_in_box) > 1:
                    if abs(ex - sx) >= abs(ey - sy) and sx > ex + 1e-6:
                        move_start = True
                    elif abs(ey - sy) > abs(ex - sx) and sy > ey + 1e-6:
                        move_start = True

                if move_start:
                    fx, fy = ex, ey
                    ox, oy = sx, sy
                    ux, uy = (sx - ex) / old_len, (sy - ey) / old_len
                    nx, ny = fx + new_span * ux, fy + new_span * uy
                    ln.dxf.start = (nx, ny, sz)
                else:
                    fx, fy = sx, sy
                    ox, oy = ex, ey
                    ux, uy = (ex - sx) / old_len, (ey - sy) / old_len
                    nx, ny = fx + new_span * ux, fy + new_span * uy
                    ln.dxf.end = (nx, ny, ez)

                dx_m, dy_m = nx - ox, ny - oy
                moved_pts: list[tuple[tuple[float, float], tuple[float, float]]] = [((ox, oy), (nx, ny))]
                secondary_old_pts: list[tuple[float, float]] = []
                joint_tol = 1e-3
                touched_contour_hs = {line_h}

                # Pass 1: Stretch orthogonal / connected contour LINEs sharing the moved endpoint `(ox, oy)`
                contour_lines = [
                    e
                    for e in msp_d
                    if e.is_alive
                    and e.dxftype() == "LINE"
                    and str(e.dxf.handle).upper() != line_h
                    and str(e.dxf.get("layer", "")).upper() not in {"FRAME", "DIM", "CENTER", "HATCH"}
                ]
                for nb in contour_lines:
                    nb_h = str(nb.dxf.handle).upper()
                    nsx, nsy, nsz = float(nb.dxf.start.x), float(nb.dxf.start.y), float(nb.dxf.start.z)
                    nex, ney, nez = float(nb.dxf.end.x), float(nb.dxf.end.y), float(nb.dxf.end.z)
                    if hypot(nsx - fx, nsy - fy) <= joint_tol or hypot(nex - fx, ney - fy) <= joint_tol:
                        continue
                    at_start = hypot(nsx - ox, nsy - oy) <= joint_tol
                    at_end = hypot(nex - ox, ney - oy) <= joint_tol
                    if not (at_start or at_end):
                        continue
                    nb_len = hypot(nex - nsx, ney - nsy)
                    is_ortho = nb_len > 1e-6 and abs(((nex - nsx) * ux + (ney - nsy) * uy) / nb_len) <= 0.05
                    if is_ortho:
                        other_x, other_y = (nex, ney) if at_start else (nsx, nsy)
                        nb.dxf.start = (nsx + dx_m, nsy + dy_m, nsz)
                        nb.dxf.end = (nex + dx_m, ney + dy_m, nez)
                        secondary_old_pts.append((other_x, other_y))
                        moved_pts.append(((other_x, other_y), (other_x + dx_m, other_y + dy_m)))
                    elif at_start:
                        nb.dxf.start = (nsx + dx_m, nsy + dy_m, nsz)
                    else:
                        nb.dxf.end = (nex + dx_m, ney + dy_m, nez)
                    touched_contour_hs.add(nb_h)
                    if nb_h not in hs:
                        hs.append(nb_h)

                # Pass 2: Move shared endpoints of parallel/adjacent contour LINEs meeting `secondary_old_pts`
                if secondary_old_pts:
                    for nb in contour_lines:
                        nb_h = str(nb.dxf.handle).upper()
                        if nb_h in touched_contour_hs:
                            continue
                        nsx, nsy, nsz = float(nb.dxf.start.x), float(nb.dxf.start.y), float(nb.dxf.start.z)
                        nex, ney, nez = float(nb.dxf.end.x), float(nb.dxf.end.y), float(nb.dxf.end.z)
                        mod_nb = False
                        if hypot(nsx - fx, nsy - fy) > joint_tol and any(
                            hypot(nsx - qx, nsy - qy) <= joint_tol for qx, qy in secondary_old_pts
                        ):
                            nb.dxf.start = (nsx + dx_m, nsy + dy_m, nsz)
                            mod_nb = True
                        if hypot(nex - fx, ney - fy) > joint_tol and any(
                            hypot(nex - qx, ney - qy) <= joint_tol for qx, qy in secondary_old_pts
                        ):
                            nb.dxf.end = (nex + dx_m, ney + dy_m, nez)
                            mod_nb = True
                        if mod_nb:
                            touched_contour_hs.add(nb_h)
                            if nb_h not in hs:
                                hs.append(nb_h)

                # Pass 3: Sync any connected contour LWPOLYLINE vertices at moved points
                for pe in msp_d:
                    if (
                        not pe.is_alive
                        or pe.dxftype() != "LWPOLYLINE"
                        or str(pe.dxf.get("layer", "")).upper() in {"FRAME", "DIM", "CENTER", "HATCH"}
                    ):
                        continue
                    rows_p = list(pe.get_points("xyseb"))
                    new_rows_p = []
                    p_mod = False
                    for rx, ry, sw, ew, blg in rows_p:
                        px_v, py_v = float(rx), float(ry)
                        if hypot(px_v - fx, py_v - fy) > joint_tol and any(
                            hypot(px_v - mpt[0][0], py_v - mpt[0][1]) <= joint_tol for mpt in moved_pts
                        ):
                            new_rows_p.append((px_v + dx_m, py_v + dy_m, sw, ew, blg))
                            p_mod = True
                        else:
                            new_rows_p.append((px_v, py_v, sw, ew, blg))
                    if p_mod:
                        pe.set_points(new_rows_p, format="xyseb")
                        ph = str(pe.dxf.handle).upper()
                        if ph not in hs:
                            hs.append(ph)

                _sync_linear_stretch_neighbors_dims_and_hatches(
                    d,
                    moved_points=moved_pts,
                    fixed_points=[(fx, fy)],
                    stretch_unit=(ux, uy),
                    old_span=old_len,
                    new_span=new_span,
                    hs=hs,
                    stretched_dim_handles_out=stretched_line_dims,
                )

            probe_l_doc = deepcopy(doc)
            probe_l_hs = [line_h]
            _mutate_line_length(probe_l_doc, probe_l_hs)
            line_checks: list[PostConditionSpec] = [
                LinearSpanEqualsCheck(handles=[line_h], length=new_span),
                *[DimensionMeasurementCheck(handle=dh, measurement=new_span) for dh in stretched_line_dims],
            ]
            return _atomic_doc_mutation(
                src_path=src_path,
                doc=doc,
                out_dxf=out_dxf,
                dry_run=dry_run,
                baseline_sha=current_sha,
                prompt=prompt_clean,
                action="set_length",
                handles=list(probe_l_hs),
                mutator=_mutate_line_length,
                post_checks=line_checks,
                summary_zh=(
                    f"已将线段 #{line_h} 长度调整为 {raw_nom_span:g}{unit_suffix}"
                    + (f"，并同步联动相邻轮廓边与 {len(stretched_line_dims)} 处关联标注" if len(probe_l_hs) > 1 else "")
                ),
                part_family=doc_part_family,
                regression_vault_dir=resolved_vault,
                feedback_scope=feedback_scope_info["scope"],
            )
        raise RevisionError("选区内未找到可调整长度或跨度的直线/轮廓图元。")

    # 3. Explicit Linear Length / Span takes strict priority when user asks for "长度/宽度/高度" (never mutates circles!)
    if m_num and has_linear_prop and not has_circle_prop:
        return _execute_linear_or_span()

    # 4. Change Hole / Circle Diameter or Radius ("把孔改成 Φ18" / "这组孔改到 Ø18" / "半径改为 12")
    if (
        confirmed_handles is None
        and (candidate_handles or box_tuple is not None)
        and (approved_diameter is not None or m_num)
        and has_circle_prop
        and not has_linear_prop
        and "框内" not in active_prompt
        and not re.search(r"外径|外圆|内径|中心孔|轴孔|内孔", active_prompt, re.IGNORECASE)
    ):
        from .scope_learning import detect_hole_groups_and_propose_scope

        scope_prop = detect_hole_groups_and_propose_scope(
            doc,
            picked_handles=working_handles,
            prompt_text=prompt_clean,
            preference_memory_path=preference_memory_path,
        )
        if (
            scope_prop["scope_intent"] == "explicit_group" or scope_prop["resolved_from_part_contour"]
        ) and scope_prop["proposed_handles"]:
            working_handles = [h for h in scope_prop["proposed_handles"] if h in by_handle]

    circles_in_box = [
        h for h in working_handles
        if by_handle[h].dxftype() in {"CIRCLE", "ARC"} and str(by_handle[h].dxf.get("layer", "")).upper() != "CENTER"
    ]
    only_circles_selected = bool(circles_in_box) and all(
        by_handle[h].dxftype() in {"CIRCLE", "ARC"} for h in working_handles
    )

    # 4a. Handle `INSERT` block-reference circles safely (`ask` vs `single_instance` vs `block_definition`),
    # including arbitrarily deep nested `INSERT`s (`ASM_10 -> ... -> HOLE_BLK`) with fail-closed truncation guard.
    def _resolve_canonical_block_name(d: ezdxf.document.Drawing, raw_name: str) -> str | None:
        cf = raw_name.casefold()
        for blk in d.blocks:
            if str(blk.name).casefold() == cf:
                return str(blk.name)
        return None

    def _collect_leaf_circle_blocks(
        d: ezdxf.document.Drawing,
        root_bname: str,
        old_radius_hint: float | None = None,
    ) -> list[str]:
        canon_root = _resolve_canonical_block_name(d, root_bname)
        if canon_root is None:
            return []
        candidates: list[tuple[str, float]] = []
        visited_blks: set[str] = set()

        def _walk_down(bname: str, cum_scale: float, depth: int) -> None:
            cf = bname.casefold()
            if depth >= _MAX_BLOCK_NESTING_DEPTH or cf in visited_blks:
                return
            canon = _resolve_canonical_block_name(d, bname)
            if canon is None:
                return
            visited_blks.add(cf)
            blk_def = d.blocks.get(canon)
            direct_circles = [
                be
                for be in blk_def
                if be.dxftype() == "CIRCLE" and str(be.dxf.get("layer", "")).upper() != "CENTER"
            ]
            if direct_circles:
                eff_min_r = min(float(be.dxf.radius) * cum_scale for be in direct_circles)
                if old_radius_hint is not None:
                    matched_hint = [
                        float(be.dxf.radius) * cum_scale
                        for be in direct_circles
                        if isclose(float(be.dxf.radius) * cum_scale, old_radius_hint, rel_tol=0.08, abs_tol=0.05)
                    ]
                    if matched_hint:
                        candidates.append((canon, matched_hint[0]))
                    else:
                        candidates.append((canon, eff_min_r))
                else:
                    candidates.append((canon, eff_min_r))
            for sub_e in blk_def:
                if sub_e.dxftype() == "INSERT":
                    sub_sx = abs(float(sub_e.dxf.get("xscale", 1.0) or 1.0)) or 1.0
                    _walk_down(str(sub_e.dxf.get("name", "") or ""), cum_scale * sub_sx, depth + 1)
            visited_blks.remove(cf)

        _walk_down(canon_root, 1.0, 0)
        if not candidates:
            return []
        if old_radius_hint is not None:
            hint_matches = [b for b, r in candidates if isclose(r, old_radius_hint, rel_tol=0.08, abs_tol=0.05)]
            if hint_matches:
                return list(dict.fromkeys(hint_matches))
        if len(candidates) > 1:
            min_cand_r = min(r for _, r in candidates)
            filtered = [b for b, r in candidates if isclose(r, min_cand_r, rel_tol=0.15, abs_tol=1e-3)]
            return list(dict.fromkeys(filtered))
        return [candidates[0][0]]

    def _analyze_block_usage_across_doc(d: ezdxf.document.Drawing, target_bname: str) -> dict[str, Any]:
        target_cf = target_bname.casefold()
        memo: dict[str, tuple[tuple[tuple[float, float], ...], int, bool]] = {}

        def _reach_target(
            container_bname: str,
            visited: frozenset[str] = frozenset(),
            depth: int = 0,
        ) -> tuple[tuple[tuple[float, float], ...], int, bool]:
            if depth >= _MAX_BLOCK_NESTING_DEPTH:
                return (), 0, True
            c_cf = container_bname.casefold()
            if c_cf in visited:
                return (), 0, True
            if not visited and depth == 0 and c_cf in memo:
                return memo[c_cf]
            canon_c = _resolve_canonical_block_name(d, container_bname)
            if canon_c is None:
                return (), 0, False

            scales_set: set[tuple[float, float]] = set()
            occ_cnt = 0
            truncated = False
            if c_cf == target_cf:
                scales_set.add((1.0, 1.0))
                occ_cnt += 1

            next_vis = visited | {c_cf}
            blk_def = d.blocks.get(canon_c)
            for sub_e in blk_def:
                if sub_e.dxftype() != "INSERT":
                    continue
                sub_name = str(sub_e.dxf.get("name", "") or "")
                sub_scales, sub_cnt, sub_trunc = _reach_target(sub_name, next_vis, depth + 1)
                if sub_trunc:
                    truncated = True
                if sub_cnt > 0:
                    sx = abs(float(sub_e.dxf.get("xscale", 1.0) or 1.0)) or 1.0
                    sy = abs(float(sub_e.dxf.get("yscale", 1.0) or 1.0)) or 1.0
                    sr, sc = _insert_array_counts(sub_e)
                    occ_cnt += sub_cnt * sr * sc
                    for csx, csy in sub_scales:
                        scales_set.add((round(sx * csx, 6), round(sy * csy, 6)))

            res_tuple = (tuple(sorted(scales_set)), occ_cnt, truncated)
            if not visited and depth == 0 and not truncated:
                memo[c_cf] = res_tuple
            return res_tuple

        msp_carriers: list[str] = []
        nested_carriers: list[str] = []
        unverified_deep_carriers: list[str] = []
        all_scales: list[tuple[float, float]] = []
        total_msp_occurrences = 0
        scan_incomplete = False

        for e in d.modelspace():
            if not e.is_alive or e.dxftype() != "INSERT":
                continue
            ename = str(e.dxf.get("name", "") or "")
            sub_scales, sub_cnt, sub_trunc = _reach_target(ename)
            eh = str(e.dxf.handle).upper()
            if sub_trunc:
                scan_incomplete = True
                unverified_deep_carriers.append(eh)
            if sub_cnt <= 0:
                continue
            msp_carriers.append(eh)
            if ename.casefold() != target_cf:
                nested_carriers.append(eh)
            esx = abs(float(e.dxf.get("xscale", 1.0) or 1.0)) or 1.0
            esy = abs(float(e.dxf.get("yscale", 1.0) or 1.0)) or 1.0
            for csx, csy in sub_scales:
                all_scales.append((esx * csx, esy * csy))
            er, ec = _insert_array_counts(e)
            total_msp_occurrences += sub_cnt * er * ec

        paperspace_occurrences = 0
        for layout in d.layouts:
            if str(layout.name).casefold() == "model":
                continue
            for pe in layout:
                if not getattr(pe, "is_alive", True) or pe.dxftype() != "INSERT":
                    continue
                pname = str(pe.dxf.get("name", "") or "")
                ps_scales, ps_cnt, ps_trunc = _reach_target(pname)
                if ps_trunc:
                    scan_incomplete = True
                if ps_cnt > 0:
                    psx = abs(float(pe.dxf.get("xscale", 1.0) or 1.0)) or 1.0
                    psy = abs(float(pe.dxf.get("yscale", 1.0) or 1.0)) or 1.0
                    for csx, csy in ps_scales:
                        all_scales.append((psx * csx, psy * csy))
                    pr, pc = _insert_array_counts(pe)
                    paperspace_occurrences += ps_cnt * pr * pc

        return {
            "msp_carrier_handles": msp_carriers,
            "nested_carrier_handles": nested_carriers,
            "unverified_deep_carrier_handles": unverified_deep_carriers,
            "scan_incomplete": scan_incomplete,
            "all_occurrence_scales": all_scales,
            "total_msp_occurrences": total_msp_occurrences,
            "paperspace_occurrences": paperspace_occurrences,
        }

    # Guard non-uniformly scaled circle-bearing INSERTs BEFORE virtual_entities() turns circles into ELLIPSEs
    # (which would otherwise leave `inserts_with_circles` empty and misroute `"把孔改成 Φ18"` into text editing!)
    if (
        not circles_in_box
        and (approved_diameter is not None or m_num)
        and (has_circle_prop or not has_linear_prop)
    ):
        aniso_cands: list[Any] = [by_handle[h] for h in working_handles if h in by_handle and by_handle[h].dxftype() == "INSERT"]
        if not aniso_cands and box_tuple is not None and effective_handle_list is None:
            for e_ins in msp:
                if e_ins.is_alive and e_ins.dxftype() == "INSERT" and str(e_ins.dxf.get("layer", "")).upper() != "FRAME":
                    if _entity_within_box(e_ins, box_tuple):
                        aniso_cands.append(e_ins)
                    else:
                        try:
                            ext_i = bbox.extents([e_ins])
                            if ext_i.has_data and not (
                                float(ext_i.extmax.x) < min(box_tuple[0], box_tuple[2])
                                or float(ext_i.extmin.x) > max(box_tuple[0], box_tuple[2])
                                or float(ext_i.extmax.y) < min(box_tuple[1], box_tuple[3])
                                or float(ext_i.extmin.y) > max(box_tuple[1], box_tuple[3])
                            ):
                                aniso_cands.append(e_ins)
                        except Exception:
                            pass
        for ins_chk in aniso_cands:
            bname_chk = str(ins_chk.dxf.get("name", "") or "")
            sx_chk = abs(float(ins_chk.dxf.get("xscale", 1.0) or 1.0))
            sy_chk = abs(float(ins_chk.dxf.get("yscale", 1.0) or 1.0))
            if not isclose(sx_chk, sy_chk, rel_tol=1e-4, abs_tol=1e-4) and _block_tree_contains_circles(doc, bname_chk):
                raise RevisionError(
                    f"块实例「{bname_chk}」(#{str(ins_chk.dxf.handle).upper()}) 存在非均匀缩放 "
                    f"(xscale={sx_chk:g}, yscale={sy_chk:g})，块内圆孔已变形为椭圆，无法按圆直径修改；"
                    "请先将块实例恢复为等比缩放 (xscale == yscale) 或按椭圆特征处理。"
                )

    inserts_with_circles = [
        h
        for h in working_handles
        if by_handle[h].dxftype() == "INSERT" and bool(_iter_virtual_circles_recursive(by_handle[h]))
    ]
    only_circle_or_insert = bool(working_handles) and all(
        by_handle[h].dxftype() in {"CIRCLE", "ARC", "INSERT"} for h in working_handles if h in by_handle
    )
    if (
        inserts_with_circles
        and (approved_diameter is not None or m_num)
        and (has_circle_prop or (only_circle_or_insert and not has_linear_prop))
    ):
        doc_lfac_ins = unit_ctx.dimlfac
        if approved_diameter is not None:
            approved_unit_ins = None if unit_ctx.doc_units == 0 else "mm"
            geom_val_ins = unit_ctx.scale_to_model(float(approved_diameter), approved_unit_ins)
            is_rad_ins = False
        else:
            assert m_num is not None
            geom_val_ins = unit_ctx.scale_to_model(float(m_num.group("val")), m_num.group("unit"))
            is_rad_ins = bool(re.search(r"半径|\bradius\b|(?<![A-Za-z])R\s*\d", active_prompt, re.IGNORECASE)) and not any(
                k in active_prompt for k in ("直径", "孔径", "外径", "内径", "Φ", "φ", "⌀", "∅", "Ø", "ø")
            )
        if geom_val_ins <= 0:
            raise RevisionError("目标孔径/半径必须大于 0")
        new_radius_ins = geom_val_ins if is_rad_ins else geom_val_ins / 2.0
        new_diam_ins = round(2.0 * new_radius_ins, 6)

        m_old_diam = re.search(
            r"从\s*[⌀∅ØøΦφ]?\s*(?P<ov>\d+(?:\.\d+)?)\s*(?P<ou>毫米|厘米|英寸|英尺|mm|cm|in|ft|m)?\s*(?:改为|改成|扩到|扩孔到|调整为|设为|变为|->|→)",
            active_prompt,
            re.IGNORECASE,
        )
        old_radius_hint: float | None = None
        if m_old_diam:
            old_geom_v = unit_ctx.scale_to_model(float(m_old_diam.group("ov")), m_old_diam.group("ou"))
            old_radius_hint = old_geom_v if is_rad_ins else (old_geom_v / 2.0)

        selected_insert_handles = list(dict.fromkeys(inserts_with_circles))
        selected_insert_set = set(selected_insert_handles)
        co_circles = list(dict.fromkeys(circles_in_box))
        guard_protected_ecosystem_handles(doc, [*selected_insert_handles, *co_circles])

        # Group all selected INSERT handles by leaf circle-bearing block definitions (transitively across nested blocks!)
        touched_blocks_order: list[str] = []
        sel_by_blk: dict[str, list[str]] = {}
        all_by_blk: dict[str, list[str]] = {}
        unsel_by_blk: dict[str, list[str]] = {}
        nested_by_blk: dict[str, list[str]] = {}
        unver_deep_by_blk: dict[str, list[str]] = {}
        scan_incomp_by_blk: dict[str, bool] = {}
        occ_scales_by_blk: dict[str, list[tuple[float, float]]] = {}
        paperspace_by_blk: dict[str, int] = {}
        total_occ_by_blk: dict[str, int] = {}

        for ih in selected_insert_handles:
            ins_e = by_handle[ih]
            ins_sx = abs(float(ins_e.dxf.get("xscale", 1.0) or 1.0)) or 1.0
            local_hint = (old_radius_hint / ins_sx) if old_radius_hint is not None else None
            raw_bname = str(ins_e.dxf.get("name", "") or "")
            leaf_blks = _collect_leaf_circle_blocks(doc, raw_bname, old_radius_hint=local_hint) or [raw_bname]
            for lb in leaf_blks:
                bkey = next((b for b in touched_blocks_order if b.casefold() == lb.casefold()), None)
                if bkey is None:
                    bkey = lb
                    touched_blocks_order.append(bkey)
                    usage = _analyze_block_usage_across_doc(doc, bkey)
                    sel_by_blk[bkey] = []
                    all_by_blk[bkey] = usage["msp_carrier_handles"]
                    unsel_by_blk[bkey] = [
                        h
                        for h in dict.fromkeys([*all_by_blk[bkey], *usage["unverified_deep_carrier_handles"]])
                        if h not in selected_insert_set
                    ]
                    nested_by_blk[bkey] = usage["nested_carrier_handles"]
                    unver_deep_by_blk[bkey] = usage["unverified_deep_carrier_handles"]
                    scan_incomp_by_blk[bkey] = bool(usage["scan_incomplete"])
                    occ_scales_by_blk[bkey] = usage["all_occurrence_scales"]
                    paperspace_by_blk[bkey] = int(usage["paperspace_occurrences"])
                    total_occ_by_blk[bkey] = int(usage["total_msp_occurrences"]) + int(usage["paperspace_occurrences"])
                if ih not in sel_by_blk[bkey]:
                    sel_by_blk[bkey].append(ih)

        all_union_blk_handles = list(dict.fromkeys(h for b in touched_blocks_order for h in all_by_blk[b]))
        unsel_union_blk_handles = list(dict.fromkeys(h for b in touched_blocks_order for h in unsel_by_blk[b]))
        nested_union_handles = list(dict.fromkeys(h for b in touched_blocks_order for h in nested_by_blk[b]))
        unver_deep_union = list(dict.fromkeys(h for b in touched_blocks_order for h in unver_deep_by_blk[b]))
        any_scan_incomplete = any(scan_incomp_by_blk[b] for b in touched_blocks_order)
        total_paperspace_refs = sum(paperspace_by_blk[b] for b in touched_blocks_order)
        total_occ_count = max(len(all_union_blk_handles) + total_paperspace_refs, sum(total_occ_by_blk[b] for b in touched_blocks_order))
        primary_blk_name = touched_blocks_order[0]
        blk_label = "、".join(touched_blocks_order)

        eff_blk_mode = (block_edit_mode or "ask").strip().lower()
        if eff_blk_mode == "instance_only":
            eff_blk_mode = "single_instance"
        any_dynamic_blk = any(is_dynamic_block_insert(doc, by_handle[ih]) for ih in selected_insert_handles if ih in by_handle)
        if any_dynamic_blk and eff_blk_mode == "ask":
            eff_blk_mode = "single_instance"
        if re.search(r"仅拆解|只改当前|仅改这(?:一|几)?处|只改这(?:一|几)?个实例|拆解当前|single_instance|instance_only", prompt_clean, re.IGNORECASE):
            eff_blk_mode = "single_instance"
        elif re.search(r"修改块定义|改块定义|全部实例|同步更新全部|同名块都改|block_definition", prompt_clean, re.IGNORECASE):
            eff_blk_mode = "block_definition"

        unselected_array_cell_count = 0
        has_partial_nested_occ = False
        if box_tuple is not None:
            for bkey in touched_blocks_order:
                bkey_cf = bkey.casefold()
                sel_tot_b = 0
                sel_matched_b = 0
                for ih in sel_by_blk[bkey]:
                    ins_e = by_handle.get(ih)
                    if ins_e is not None:
                        t_cnt, m_cnt = _count_leaf_occurrences_in_insert(ins_e, bkey_cf, box_tuple)
                        sel_tot_b += t_cnt
                        sel_matched_b += m_cnt
                unselected_array_cell_count += max(0, sel_tot_b - sel_matched_b)
                if total_occ_by_blk[bkey] > sel_matched_b:
                    has_partial_nested_occ = True

        # Fail-closed: hitting nesting ceiling, cyclic block graph, partial array INSERT,
        # or partially-selected nested block occurrences NEVER assumes zero unselected references!
        has_unselected_refs = (
            bool(unsel_union_blk_handles)
            or (total_paperspace_refs > 0)
            or (unselected_array_cell_count > 0)
            or has_partial_nested_occ
            or any_scan_incomplete
        )
        if has_unselected_refs and eff_blk_mode == "ask":
            unsel_total_cnt = len(unsel_union_blk_handles) + total_paperspace_refs + unselected_array_cell_count
            nested_note = (
                f"（含嵌套装配块引用 #{', #'.join(nested_union_handles)}）"
                if nested_union_handles
                else (
                    f"（检测到超深或循环嵌套块 #{', #'.join(unver_deep_union)} 尚未完成全量展开，已保守保留原块定义）"
                    if any_scan_incomplete
                    else (
                        f"（含阵列块 MINSERT 框外 {unselected_array_cell_count} 处未选单元）"
                        if unselected_array_cell_count > 0
                        else ""
                    )
                )
            )
            allowed_opts = ["single_instance"] if any_scan_incomplete else ["single_instance", "block_definition"]
            return {
                "mode": "block_scope_confirmation",
                "status": "confirmation_required",
                "prompt": prompt_clean,
                "baseline_sha256": current_sha,
                "output_path": None,
                "block_reference_info": {
                    "insert_handle": selected_insert_handles[0],
                    "selected_insert_handles": selected_insert_handles,
                    "selected_count": len(selected_insert_handles),
                    "block_name": primary_blk_name,
                    "block_names": touched_blocks_order,
                    "total_instances": total_occ_count,
                    "all_instance_handles": all_union_blk_handles,
                    "unselected_instance_handles": unsel_union_blk_handles,
                    "unselected_array_cell_count": unselected_array_cell_count,
                    "nested_carrier_handles": nested_union_handles,
                    "unverified_deep_carrier_handles": unver_deep_union,
                    "reference_scan_incomplete": any_scan_incomplete,
                    "paperspace_reference_count": total_paperspace_refs,
                    "co_selected_circle_handles": co_circles,
                    "target_nominal_diameter": round(2.0 * new_radius_ins * doc_lfac_ins, 4),
                    "options": allowed_opts,
                },
                "summary_zh": (
                    f"已选中的 {len(selected_insert_handles)} 处圆孔关联块定义「{blk_label}」（全图共 {total_occ_count} 处直接/嵌套/阵列引用，"
                    f"另有 {max(unsel_total_cnt, 1 if any_scan_incomplete else 0)} 处未选中或未完全展开引用{nested_note}）："
                    f"请确认使用『仅拆解已选的 {len(selected_insert_handles)} 处实例修改 (single_instance)』"
                    + ("" if any_scan_incomplete else f"，或『修改块定义同步更新全部 {total_occ_count} 处 (block_definition)』")
                    + "。"
                ),
            }

        # Check whether uniform block-definition update is geometrically valid across ALL direct & nested occurrences
        uniform_scale_by_blk: dict[str, float] = {}
        can_use_blk_def = (not any_scan_incomplete) and (not any_dynamic_blk)
        for bkey in touched_blocks_order:
            if not can_use_blk_def:
                break
            occ_pairs = occ_scales_by_blk[bkey]
            if not occ_pairs:
                can_use_blk_def = False
                break
            scales = {round(sx, 5) for sx, _ in occ_pairs}
            anisotropic = any(abs(sx - sy) > 1e-4 for sx, sy in occ_pairs)
            if len(scales) != 1 or anisotropic:
                can_use_blk_def = False
                break
            uniform_scale_by_blk[bkey] = next(iter(scales))

        if eff_blk_mode == "block_definition" and not can_use_blk_def:
            reason_blk = (
                f"块「{blk_label}」存在超深或循环嵌套引用，无法安全证明全局块定义修改范围，请改用 single_instance 模式。"
                if any_scan_incomplete
                else f"块「{blk_label}」存在非一致缩放实例，无法仅改块定义使所有实例孔径一致，请改用 single_instance 模式。"
            )
            raise RevisionError(reason_blk)

        use_blk_def = eff_blk_mode == "block_definition" or (
            eff_blk_mode == "ask" and not has_unselected_refs and can_use_blk_def
        )
        if use_blk_def:
            guard_protected_ecosystem_handles(doc, [*all_union_blk_handles, *co_circles])

            def _apply_blk_def_geom(d: ezdxf.document.Drawing) -> None:
                for bkey in touched_blocks_order:
                    blk_def = d.blocks.get(bkey)
                    sc_b = uniform_scale_by_blk[bkey]
                    blk_r = new_radius_ins / sc_b
                    blk_circles = [
                        be
                        for be in blk_def
                        if be.dxftype() == "CIRCLE" and str(be.dxf.get("layer", "")).upper() != "CENTER"
                    ]
                    if len(blk_circles) > 1:
                        if old_radius_hint is not None:
                            hint_b = old_radius_hint / sc_b
                            matched_bc = [
                                be for be in blk_circles if isclose(float(be.dxf.radius), hint_b, rel_tol=0.08, abs_tol=0.05)
                            ]
                            if matched_bc:
                                blk_circles = matched_bc
                            else:
                                min_br = min(float(be.dxf.radius) for be in blk_circles)
                                blk_circles = [
                                    be for be in blk_circles if isclose(float(be.dxf.radius), min_br, rel_tol=0.15, abs_tol=1e-3)
                                ]
                        else:
                            min_br = min(float(be.dxf.radius) for be in blk_circles)
                            blk_circles = [
                                be for be in blk_circles if isclose(float(be.dxf.radius), min_br, rel_tol=0.15, abs_tol=1e-3)
                            ]
                    for be in blk_circles:
                        be.dxf.radius = blk_r
                if co_circles:
                    co_set = set(co_circles)
                    for ent in d.modelspace():
                        if str(ent.dxf.handle).upper() in co_set and ent.dxftype() == "CIRCLE":
                            ent.dxf.radius = new_radius_ins

            probe_def_doc = deepcopy(doc)
            _apply_blk_def_geom(probe_def_doc)
            probe_def_by_h = {str(e.dxf.handle).upper(): e for e in probe_def_doc.modelspace()}
            resized_geoms_def: list[tuple[float, float, float]] = []
            for ih in all_union_blk_handles:
                before_ins = by_handle.get(ih)
                after_ins = probe_def_by_h.get(ih)
                if before_ins is None or after_ins is None:
                    continue
                for b_vc, a_vc in zip(
                    _iter_virtual_circles_recursive(before_ins),
                    _iter_virtual_circles_recursive(after_ins),
                ):
                    br = float(b_vc.dxf.radius)
                    ar = float(a_vc.dxf.radius)
                    if abs(ar - br) > 1e-6:
                        bcx, bcy = _circle_wcs_center_2d(b_vc)
                        resized_geoms_def.append((bcx, bcy, br))
            for ch in co_circles:
                c_ent = by_handle.get(ch)
                if c_ent is not None and c_ent.dxftype() == "CIRCLE":
                    cr = float(c_ent.dxf.radius)
                    if abs(new_radius_ins - cr) > 1e-6:
                        ccx, ccy = _circle_wcs_center_2d(c_ent)
                        resized_geoms_def.append((ccx, ccy, cr))

            assoc_dims_def = _find_associated_circle_dimensions(doc, msp, resized_geoms_def)
            grp_extra_def, grp_ops_def = _plan_group_circle_callout_splits(
                doc,
                resized_geoms_def,
                new_radius_ins,
                is_radius=is_rad_ins,
                assoc_dims=assoc_dims_def,
            )

            def _mutate_blk_def(d: ezdxf.document.Drawing, hs: list[str]) -> None:
                _apply_blk_def_geom(d)
                _sync_associated_circle_dimensions(d, assoc_dims_def, new_radius_ins)
                _apply_group_circle_callout_splits(d, grp_ops_def, hs)
                for hh in _sync_concentric_hatch_islands(d, resized_geoms_def, new_radius_ins):
                    if hh not in hs:
                        hs.append(hh)

            circle_def_check_handles = [*all_union_blk_handles, *co_circles]
            touched_def_handles = list(dict.fromkeys([*circle_def_check_handles, *assoc_dims_def.keys(), *grp_extra_def]))
            post_checks_def: list[PostConditionSpec] = [
                CircleDiameterEqualsCheck(handles=circle_def_check_handles, diameter=new_diam_ins),
            ]
            for dh, (is_rad_d, _, _, _) in assoc_dims_def.items():
                post_checks_def.append(
                    DimensionMeasurementCheck(
                        handle=dh,
                        measurement=new_radius_ins if is_rad_d else new_diam_ins,
                    )
                )
            return _atomic_doc_mutation(
                src_path=src_path,
                doc=doc,
                out_dxf=out_dxf,
                dry_run=dry_run,
                baseline_sha=current_sha,
                prompt=prompt_clean,
                action="resize_block_definition_circle",
                handles=touched_def_handles,
                dependencies=_sync_concentric_hatch_islands(doc, resized_geoms_def, new_radius_ins, plan_only=True),
                planned_additions=_callout_additions(grp_ops_def),
                mutator=_mutate_blk_def,
                post_checks=post_checks_def,
                summary_zh=(
                    f"已修改块定义「{blk_label}」，同步将 {total_occ_count} 处直接/嵌套块实例"
                    + (f"及 {len(co_circles)} 处独立圆孔" if co_circles else "")
                    + f"更新为 ⌀{round(new_diam_ins * doc_lfac_ins, 4):g}{unit_suffix}"
                    + (f"，并同步更新 {len(assoc_dims_def)} 处关联标注" if assoc_dims_def else "")
                ),
                part_family=doc_part_family,
                regression_vault_dir=resolved_vault,
                feedback_scope=feedback_scope_info["scope"],
            )

        # Multi-instance surgical explode + resize (`single_instance` across ALL selected INSERTs + co-selected circles,
        # recursively exploding nested INSERTs that contain target circles while leaving unselected assemblies intact)
        created_circle_handles: list[str] = []
        resized_geoms_single: list[tuple[float, float, float]] = []
        assoc_dims_single: dict[str, tuple[bool, tuple[float, float], float, float]] = {}
        touched_single_blk: list[str] = [*selected_insert_handles, *co_circles]

        def _explode_insert_to_circles(msp_obj: Any, root_ins: Any, hs: list[str], depth: int = 0) -> list[Any]:
            if depth >= _MAX_BLOCK_NESTING_DEPTH:
                raise RevisionError(f"块实例嵌套深度超过安全上限 ({_MAX_BLOCK_NESTING_DEPTH})，已中止拆解")
            exploded_items = _explode_insert_one_level_safe(msp_obj.doc, msp_obj, root_ins)
            direct_cs: list[Any] = []
            for ex_e in exploded_items:
                eh_new = str(ex_e.dxf.handle).upper()
                if eh_new not in hs:
                    hs.append(eh_new)
                if ex_e.dxftype() == "CIRCLE" and str(ex_e.dxf.get("layer", "")).upper() != "CENTER":
                    direct_cs.append(ex_e)
                elif ex_e.dxftype() == "INSERT" and bool(_iter_virtual_circles_recursive(ex_e)):
                    if _is_array_insert(ex_e):
                        if box_tuple is not None:
                            matched_sub, preserved_sub = _partition_array_cells(ex_e, box_tuple)
                            if matched_sub:
                                for p_sub in preserved_sub:
                                    kept_sub = _materialize_insert_cell(msp_obj, ex_e, p_sub)
                                    kept_sub_h = str(kept_sub.dxf.handle).upper()
                                    if kept_sub_h not in hs:
                                        hs.append(kept_sub_h)
                                for m_sub in matched_sub:
                                    mat_sub = _materialize_insert_cell(msp_obj, ex_e, m_sub)
                                    mat_sub_h = str(mat_sub.dxf.handle).upper()
                                    if mat_sub_h not in hs:
                                        hs.append(mat_sub_h)
                                    direct_cs.extend(_explode_insert_to_circles(msp_obj, mat_sub, hs, depth + 1))
                                msp_obj.delete_entity(ex_e)
                        else:
                            sub_cells = _iter_insert_cells(ex_e)
                            for sub_cell in sub_cells:
                                mat_sub = _materialize_insert_cell(msp_obj, ex_e, sub_cell)
                                mat_sub_h = str(mat_sub.dxf.handle).upper()
                                if mat_sub_h not in hs:
                                    hs.append(mat_sub_h)
                                direct_cs.extend(_explode_insert_to_circles(msp_obj, mat_sub, hs, depth + 1))
                            msp_obj.delete_entity(ex_e)
                    else:
                        if box_tuple is not None:
                            sub_in_box = _entity_within_box(ex_e, box_tuple) or any(
                                _circle_within_box(vc, box_tuple) or _circle_within_box(vc, box_tuple, center_only=True)
                                for vc in _iter_virtual_circles_recursive(ex_e)
                            )
                            if not sub_in_box:
                                continue
                        direct_cs.extend(_explode_insert_to_circles(msp_obj, ex_e, hs, depth + 1))
            return direct_cs

        def _mutate_selected_blks(d: ezdxf.document.Drawing, hs: list[str]) -> None:
            created_circle_handles.clear()
            resized_geoms_single.clear()
            msp_d = d.modelspace()
            for ins_h in selected_insert_handles:
                target_ins_ent = next((e for e in msp_d if str(e.dxf.handle).upper() == ins_h), None)
                if target_ins_ent is None:
                    raise RevisionError(f"未找到待拆解块实例 #{ins_h}")
                if _is_array_insert(target_ins_ent):
                    matched_cells, preserved_cells = _partition_array_cells(target_ins_ent, box_tuple)
                    if not matched_cells:
                        raise RevisionError(f"阵列块实例 #{ins_h} 在选区内未发现可修改单元")
                    for p_cell in preserved_cells:
                        kept_ins = _materialize_insert_cell(msp_d, target_ins_ent, p_cell)
                        kept_h = str(kept_ins.dxf.handle).upper()
                        if kept_h not in hs:
                            hs.append(kept_h)
                    exp_circles: list[Any] = []
                    for m_cell in matched_cells:
                        mat_cell = _materialize_insert_cell(msp_d, target_ins_ent, m_cell)
                        mat_h = str(mat_cell.dxf.handle).upper()
                        if mat_h not in hs:
                            hs.append(mat_h)
                        exp_circles.extend(_explode_insert_to_circles(msp_d, mat_cell, hs))
                    msp_d.delete_entity(target_ins_ent)
                else:
                    exp_circles = _explode_insert_to_circles(msp_d, target_ins_ent, hs)
                if not exp_circles:
                    raise RevisionError(f"块实例 #{ins_h} 拆解后未发现可修改圆孔")
                if box_tuple is not None and len(exp_circles) > 1:
                    in_box_ec = [c for c in exp_circles if _circle_within_box(c, box_tuple)]
                    if not in_box_ec:
                        in_box_ec = [c for c in exp_circles if _circle_within_box(c, box_tuple, center_only=True)]
                    if in_box_ec:
                        exp_circles = in_box_ec
                if len(exp_circles) > 1:
                    if old_radius_hint is not None:
                        matched_ec = [
                            c for c in exp_circles if isclose(float(c.dxf.radius), old_radius_hint, rel_tol=0.08, abs_tol=0.05)
                        ]
                        if matched_ec:
                            exp_circles = matched_ec
                        else:
                            min_er = min(float(c.dxf.radius) for c in exp_circles)
                            exp_circles = [
                                c for c in exp_circles if isclose(float(c.dxf.radius), min_er, rel_tol=0.15, abs_tol=1e-3)
                            ]
                    else:
                        min_er = min(float(c.dxf.radius) for c in exp_circles)
                        exp_circles = [
                            c for c in exp_circles if isclose(float(c.dxf.radius), min_er, rel_tol=0.15, abs_tol=1e-3)
                        ]
                for c_ent in exp_circles:
                    old_cr = float(c_ent.dxf.radius)
                    ccx, ccy = _circle_wcs_center_2d(c_ent)
                    resized_geoms_single.append((ccx, ccy, old_cr))
                    c_ent.dxf.radius = new_radius_ins
                    created_circle_handles.append(str(c_ent.dxf.handle).upper())
            if co_circles:
                co_set = set(co_circles)
                for ent in msp_d:
                    eh_c = str(ent.dxf.handle).upper()
                    if eh_c in co_set and ent.dxftype() == "CIRCLE":
                        old_cr = float(ent.dxf.radius)
                        ccx, ccy = _circle_wcs_center_2d(ent)
                        resized_geoms_single.append((ccx, ccy, old_cr))
                        ent.dxf.radius = new_radius_ins
                        created_circle_handles.append(eh_c)
            _sync_associated_circle_dimensions(d, assoc_dims_single, new_radius_ins)
            _apply_group_circle_callout_splits(d, grp_ops_single, hs)
            for hh in _sync_concentric_hatch_islands(d, resized_geoms_single, new_radius_ins):
                if hh not in hs:
                    hs.append(hh)

        grp_ops_single: list[dict[str, Any]] = []
        probe_doc = deepcopy(doc)
        probe_hs = list(touched_single_blk)
        _mutate_selected_blks(probe_doc, probe_hs)
        if len(created_circle_handles) < len(selected_insert_handles) + len(co_circles):
            raise RevisionError("块实例圆孔重算数量少于已选目标数量，已中止写盘")
        assoc_dims_single.update(_find_associated_circle_dimensions(doc, msp, resized_geoms_single))
        grp_extra_single, grp_ops_single = _plan_group_circle_callout_splits(
            doc,
            resized_geoms_single,
            new_radius_ins,
            is_radius=is_rad_ins,
            assoc_dims=assoc_dims_single,
        )
        for dh in [*assoc_dims_single.keys(), *grp_extra_single]:
            if dh not in touched_single_blk:
                touched_single_blk.append(dh)
        post_chk_blk: list[PostConditionSpec] = [
            CircleDiameterEqualsCheck(handles=list(created_circle_handles), diameter=new_diam_ins),
            ResizedCircleDimensionsSyncedCheck(),
        ]
        for dh, (is_rad_s, _, _, _) in assoc_dims_single.items():
            post_chk_blk.append(
                DimensionMeasurementCheck(
                    handle=dh,
                    measurement=new_radius_ins if is_rad_s else new_diam_ins,
                )
            )
        preserved_blk_cnt = len(unsel_union_blk_handles) + unselected_array_cell_count
        return _atomic_doc_mutation(
            src_path=src_path,
            doc=doc,
            out_dxf=out_dxf,
            dry_run=dry_run,
            baseline_sha=current_sha,
            prompt=prompt_clean,
            action="resize_single_insert_circle",
            handles=touched_single_blk,
            dependencies=[h for h in probe_hs if h in by_handle],
            planned_additions=_probe_additions(doc, probe_doc, probe_hs) + _callout_additions(grp_ops_single),
            mutator=_mutate_selected_blks,
            post_checks=post_chk_blk,
            summary_zh=(
                f"已拆解所选 {len(selected_insert_handles)} 处块实例（「{blk_label}」，其余 "
                f"{preserved_blk_cnt} 处未选同名块/阵列单元保持原样）并将全部已选孔径更新为 "
                f"⌀{round(new_diam_ins * doc_lfac_ins, 4):g}{unit_suffix}"
                + (f"，并同步更新 {len(assoc_dims_single)} 处关联标注" if assoc_dims_single else "")
            ),
            part_family=doc_part_family,
            regression_vault_dir=resolved_vault,
            feedback_scope=feedback_scope_info["scope"],
        )

    if circles_in_box and (approved_diameter is not None or m_num) and (has_circle_prop or (only_circles_selected and not has_linear_prop)):
        doc_lfac = unit_ctx.dimlfac
        if approved_diameter is not None:
            approved_unit = None if unit_ctx.doc_units == 0 else "mm"
            converted_val = unit_ctx.scale_to_model(float(approved_diameter), approved_unit)
            is_radius = False
        else:
            assert m_num is not None
            converted_val = unit_ctx.scale_to_model(float(m_num.group("val")), m_num.group("unit"))
            is_radius = bool(re.search(r"半径|\bradius\b|(?<![A-Za-z])R\s*\d", active_prompt, re.IGNORECASE)) and not any(
                k in active_prompt for k in ("直径", "孔径", "外径", "内径", "Φ", "φ", "⌀", "∅", "Ø", "ø")
            )
        if converted_val <= 0:
            raise RevisionError("目标孔径/半径必须大于 0")
        new_radius = converted_val if is_radius else converted_val / 2.0

        radii_map = {h: float(by_handle[h].dxf.radius) for h in circles_in_box}
        if confirmed_handles is not None:
            target_circles = list(circles_in_box)
        elif len(set(round(r, 4) for r in radii_map.values())) > 1 and any(
            k in active_prompt for k in ("螺栓孔", "安装孔", "小孔", "孔")
        ):
            min_r = min(radii_map.values())
            max_r = max(radii_map.values())
            # Exclude large outer/bore circles while keeping mixed-size bolt holes when box covers bolt ring
            if max_r > min_r * 2.1:
                target_circles = [h for h, r in radii_map.items() if r < max_r * 0.48]
            else:
                target_circles = [h for h, r in radii_map.items() if isclose(r, min_r, abs_tol=1e-3)]
        else:
            target_circles = circles_in_box

        new_diam = round(2.0 * new_radius, 6)
        # A second redline can resize holes with different previous diameters.
        # Match each dimension using the radius of its own circle and its effective `dimlfac`.
        by_radius: dict[float, list[tuple[float, float, float]]] = {}
        for handle in target_circles:
            cx, cy = _circle_wcs_center_2d(by_handle[handle])
            radius = radii_map[handle]
            by_radius.setdefault(radius, []).append((cx, cy, radius))

        assoc_dims: dict[str, tuple[bool, tuple[float, float], float, float]] = {}
        for ent in msp.query("DIMENSION"):
            dim_lfac_ent = resolve_effective_dimlfac(doc, ent)
            for radius, target_geom in by_radius.items():
                matched, radial, center = _match_associated_circle_dimension(
                    ent, target_geom, 2 * radius, radius, dim_lfac=dim_lfac_ent
                )
                if matched and center is not None:
                    assoc_dims[str(ent.dxf.handle).upper()] = (radial, center, radius, dim_lfac_ent)
                    break

        resized_geoms_direct = [
            item
            for target_geom in by_radius.values()
            for item in target_geom
        ]
        grp_extra_direct, grp_ops_direct = _plan_group_circle_callout_splits(
            doc,
            resized_geoms_direct,
            new_radius,
            is_radius=is_radius,
            assoc_dims=assoc_dims,
        )
        all_touched_handles = list(dict.fromkeys([*target_circles, *assoc_dims.keys(), *grp_extra_direct]))

        def _mutate_circles(d: ezdxf.document.Drawing, hs: list[str]) -> None:
            circle_set = set(target_circles)
            for ent in d.modelspace():
                eh = str(ent.dxf.handle).upper()
                if eh in circle_set:
                    ent.dxf.radius = new_radius
            _sync_associated_circle_dimensions(d, assoc_dims, new_radius)
            _apply_group_circle_callout_splits(d, grp_ops_direct, hs)
            for hh in _sync_concentric_hatch_islands(d, resized_geoms_direct, new_radius):
                if hh not in hs:
                    hs.append(hh)

        disp_new_diam = round(new_diam * doc_lfac, 4)
        return _atomic_doc_mutation(
            src_path=src_path,
            doc=doc,
            out_dxf=out_dxf,
            dry_run=dry_run,
            baseline_sha=current_sha,
            prompt=prompt_clean,
            action="resize_circle",
            handles=all_touched_handles,
            dependencies=_sync_concentric_hatch_islands(doc, resized_geoms_direct, new_radius, plan_only=True),
            planned_additions=_callout_additions(grp_ops_direct),
            mutator=_mutate_circles,
            post_checks=[
                CircleDiameterEqualsCheck(handles=target_circles, diameter=new_diam),
                ResizedCircleDimensionsSyncedCheck(),
            ],
            summary_zh=(
                f"已将框内 {len(target_circles)} 处圆孔更新为 ⌀{disp_new_diam:g}{unit_suffix}"
                + (f"（原 ⌀{round(2 * next(iter(by_radius)) * doc_lfac, 4):g}{unit_suffix}）" if len(by_radius) == 1 else "")
                + (f" [DIMLFAC={doc_lfac:g}]" if not isclose(doc_lfac, 1.0, abs_tol=1e-4) else "")
                + (f"，并同步更新 {len(assoc_dims)} 处关联标注" if assoc_dims else "")
            ),
            part_family=doc_part_family,
            regression_vault_dir=resolved_vault,
            feedback_scope=feedback_scope_info["scope"],
        )

    # 4b. Secondary linear fallback if both circle & linear words appeared without matching circles
    if m_num and has_linear_prop:
        return _execute_linear_or_span()

    # ------------------------------------------------------------------
    # 5. Text / Material / Roughness / Tolerance / Block ATTRIB Replacement
    # ------------------------------------------------------------------
    def _ent_searchable_text(ent: Any) -> str:
        dt = ent.dxftype()
        if dt == "TEXT":
            return str(ent.dxf.get("text", ""))
        if dt == "MTEXT":
            return ent.plain_text()
        if dt == "INSERT":
            return " | ".join(
                f"{a.dxf.get('tag', '')}={a.dxf.get('text', '')}"
                for a in getattr(ent, "attribs", [])
            )
        return ""

    texts_in_box = [
        h
        for h in working_handles
        if by_handle[h].dxftype() in {"TEXT", "MTEXT"}
        or (by_handle[h].dxftype() == "INSERT" and len(list(getattr(by_handle[h], "attribs", []))) > 0)
    ]
    m_ra = re.search(r"(?:粗糙度\s*(?:改成|改为|设为)?|(?:改成|改为|设为)\s*)Ra\s*(?P<ra>\d+(?:\.\d+)?)", active_prompt, re.IGNORECASE)
    if not m_ra:
        m_ra = re.search(r"粗糙度\s*(?:改成|改为|设为)?\s*(?P<ra>\d+(?:\.\d+)?)", active_prompt)
    if texts_in_box and m_ra:
        new_ra = f"Ra {m_ra.group('ra')}"
        ra_cands = [
            h for h in texts_in_box
            if "ra" in _ent_searchable_text(by_handle[h]).lower()
        ] or [texts_in_box[0]]

        def _set_ra_txt(d: ezdxf.document.Drawing, hs: Sequence[str]) -> None:
            for ent in d.modelspace():
                if str(ent.dxf.handle).upper() not in set(hs):
                    continue
                if ent.dxftype() == "TEXT":
                    ent.dxf.text = new_ra
                elif ent.dxftype() == "MTEXT":
                    ent.text = new_ra
                elif ent.dxftype() == "INSERT":
                    for att in getattr(ent, "attribs", []):
                        if "ra" in str(att.dxf.get("text", "")).lower():
                            att.dxf.text = new_ra

        return _atomic_doc_mutation(
            src_path=src_path,
            doc=doc,
            out_dxf=out_dxf,
            dry_run=dry_run,
            baseline_sha=current_sha,
            prompt=prompt_clean,
            action="edit_text",
            handles=ra_cands,
            mutator=_set_ra_txt,
            post_checks=[TextContainsCheck(handles=ra_cands, expected_substring=new_ra)],
            summary_zh=f"已将框内粗糙度数值更新为「{new_ra}」",
            part_family=doc_part_family,
            regression_vault_dir=resolved_vault,
            feedback_scope=feedback_scope_info["scope"],
        )

    m_pair = re.search(r"把\s*(?P<old>.+?)\s*(?:改成|改为|替换成|换成)\s*(?P<new>.+)$", active_prompt)
    m_mat = re.search(r"(?:材料|材质)\s*(?:改成|改为|设为|换成)[:：]?\s*(?P<new>.+)$", active_prompt)
    m_set_txt = re.search(
        r"(?:(?P<field>图号|图名|标题|比例|材料|材质|文字|文本|公差|基准)\s*(?:改成|改为|设为|换成)|(?:改为|改成))\s*[:：]?\s*(?P<new>[^，。]+)$",
        active_prompt,
    )
    if texts_in_box and (m_pair or m_mat or m_set_txt):
        if m_pair:
            old_sub = m_pair.group("old").strip()
            new_sub = m_pair.group("new").strip()
            matched_t = [
                h for h in texts_in_box
                if old_sub in _ent_searchable_text(by_handle[h])
            ]
            if not matched_t:
                raise RevisionError(f"框内未找到包含「{old_sub}」的文字或块属性图元。")

            def _rep_sub(d: ezdxf.document.Drawing, hs: Sequence[str]) -> None:
                for ent in d.modelspace():
                    if str(ent.dxf.handle).upper() in set(hs):
                        if ent.dxftype() == "TEXT":
                            ent.dxf.text = str(ent.dxf.text).replace(old_sub, new_sub)
                        elif ent.dxftype() == "MTEXT":
                            ent.text = ent.text.replace(old_sub, new_sub)
                        elif ent.dxftype() == "INSERT":
                            for att in getattr(ent, "attribs", []):
                                cur_a = str(att.dxf.get("text", ""))
                                if old_sub in cur_a:
                                    att.dxf.text = cur_a.replace(old_sub, new_sub)

            return _atomic_doc_mutation(
                src_path=src_path,
                doc=doc,
                out_dxf=out_dxf,
                dry_run=dry_run,
                baseline_sha=current_sha,
                prompt=prompt_clean,
                action="edit_text",
                handles=matched_t,
                mutator=_rep_sub,
                post_checks=[TextContainsCheck(handles=matched_t, expected_substring=new_sub)],
                summary_zh=f"已将框内 {len(matched_t)} 处文字/块属性「{old_sub}」更新为「{new_sub}」",
                part_family=doc_part_family,
                regression_vault_dir=resolved_vault,
                feedback_scope=feedback_scope_info["scope"],
            )

        new_val = (m_mat.group("new") if m_mat else m_set_txt.group("new")).strip()  # type: ignore[union-attr]
        field_hint = "材料" if m_mat else ((m_set_txt.group("field") or "") if m_set_txt else "")
        tag_keywords: tuple[str, ...] = ()
        if field_hint in {"材料", "材质"}:
            tag_keywords = ("MAT", "MATERIAL", "材料", "材质")
        elif field_hint == "图号":
            tag_keywords = ("DWG", "DRAWING", "NO", "CODE", "图号", "代号")
        elif field_hint in {"图名", "标题"}:
            tag_keywords = ("TITLE", "NAME", "图名", "名称")
        elif field_hint == "比例":
            tag_keywords = ("SCALE", "比例")

        if m_mat:
            mat_cands = [
                h for h in texts_in_box
                if by_handle[h].dxftype() == "INSERT"
                or str(by_handle[h].dxf.get("text", "")).strip() not in {"材料", "MATL", "图名", "TITLE"}
            ]
            target_t = [mat_cands[-1]] if mat_cands else [texts_in_box[0]]
        else:
            ins_cands = [h for h in texts_in_box if by_handle[h].dxftype() == "INSERT"]
            target_t = [ins_cands[0]] if (ins_cands and tag_keywords) else [texts_in_box[0]]

        def _set_txt(d: ezdxf.document.Drawing, hs: Sequence[str]) -> None:
            for ent in d.modelspace():
                if str(ent.dxf.handle).upper() in set(hs):
                    if ent.dxftype() == "TEXT":
                        if "材料：" in str(ent.dxf.text):
                            ent.dxf.text = f"材料：{new_val}"
                        else:
                            ent.dxf.text = new_val
                    elif ent.dxftype() == "MTEXT":
                        ent.text = new_val
                    elif ent.dxftype() == "INSERT":
                        atts = list(getattr(ent, "attribs", []))
                        if not atts:
                            continue
                        matched_atts = (
                            [
                                a for a in atts
                                if any(kw in str(a.dxf.get("tag", "")).upper() for kw in tag_keywords)
                            ]
                            if tag_keywords
                            else []
                        )
                        for att in (matched_atts or [atts[0]]):
                            att.dxf.text = new_val

        return _atomic_doc_mutation(
            src_path=src_path,
            doc=doc,
            out_dxf=out_dxf,
            dry_run=dry_run,
            baseline_sha=current_sha,
            prompt=prompt_clean,
            action="edit_text",
            handles=target_t,
            mutator=_set_txt,
            post_checks=[TextContainsCheck(handles=target_t, expected_substring=new_val)],
            summary_zh=f"已将框内目标文字/块属性更新为「{new_val}」",
            part_family=doc_part_family,
            regression_vault_dir=resolved_vault,
            feedback_scope=feedback_scope_info["scope"],
        )

    raise RevisionError(
        f"未能将「{prompt_clean}」解析为明确的局部改图动作。支持示例：『删掉虚线』、『把孔改成 Φ18』、『长度改成 90』、『往右移 15』、『材料改成 40Cr』。"
    )


def _atomic_doc_mutation(
    *,
    src_path: Path,
    doc: ezdxf.document.Drawing,
    out_dxf: Path,
    dry_run: bool,
    baseline_sha: str,
    prompt: str,
    action: str,
    handles: list[str],
    mutator: Any,
    dependencies: Sequence[str] = (),
    planned_additions: Sequence[tuple[str, str]] = (),
    post_checks: Sequence[PostConditionSpec] = (),
    summary_zh: str,
    part_family: str = "*",
    regression_vault_dir: Path | None = None,
    feedback_scope: str = "single_drawing",
) -> dict[str, Any]:
    if not dry_run and os.path.lexists(out_dxf):
        raise RevisionError(f"修订目标已存在，请改用新的输出目录或文件名：{out_dxf}")
    authorized = {h.upper() for h in (*handles, *dependencies)}
    additions = [
        {"dxftype": kind, "layer": layer, "count": count}
        for (kind, layer), count in sorted(Counter(planned_additions).items())
    ]
    effective_checks: list[PostConditionSpec | dict[str, Any]] = list(post_checks)
    ast_out = compile_nl_intent(
        prompt,
        doc=doc,
        candidate_handles=handles,
        allow_question_pin=True,
    )
    if not ast_out.operations:
        ast_out.operations = [
            IntentOp(
                op=action,
                raw_clause=ast_out.affirmative_text or prompt,
                target_handles=[str(h).upper() for h in handles],
            )
        ]
    else:
        for op_i in ast_out.operations:
            op_i.target_handles = [str(h).upper() for h in handles]
    if not effective_checks:
        effective_checks.extend(derive_post_checks_from_ast(ast_out.operations, ast_out.unit_context))
    applied_experience: list[dict[str, Any]] = []
    if regression_vault_dir is not None:
        from cad_skill_core.benchmark.regression_flywheel import get_promoted_checks_for_task

        promoted_items = get_promoted_checks_for_task(
            regression_vault_dir,
            part_family=part_family,
            operation_type=action,
        )
        existing_types = {
            (c.check if hasattr(c, "check") else c.get("check"))
            for c in effective_checks
        }
        for item in promoted_items:
            chk_spec = item["check_spec"]
            applied_experience.append(item)
            if chk_spec.get("check") not in existing_types:
                effective_checks.append(chk_spec)
    ast_out.derived_post_checks = [
        (c.model_dump(mode="json") if hasattr(c, "model_dump") else dict(c))
        for c in effective_checks
    ]

    from cad_skill_core.inspection.revision_scope import match_planned_additions
    from .dwg_ecosystem import guard_protected_ecosystem_handles

    scratch = deepcopy(doc)
    guard_protected_ecosystem_handles(scratch, sorted(authorized))
    before_snap = snapshot_modelspace(doc)
    if not authorized.issubset(before_snap):
        raise RevisionError("授权范围包含基线模型空间以外的句柄。")
    # This private log may include transient INSERTs destroyed by recursive
    # explosion. It is evidence of work, never a source of permissions.
    modified_handles = list(handles)
    checkpoint = DocumentCheckpoint(scratch)
    try:
        mutator(scratch, modified_handles)
        _sanitize_dangling_dimstyle_arrows(scratch)
        auditor = scratch.audit()
        if auditor.has_errors:
            raise RevisionError(f"改图后 DXF 结构校验未通过: {auditor.errors}")
        created, differences = match_planned_additions(doc, scratch, additions)
        if differences:
            raise RevisionError(f"新增图元与预定类型、图层或数量不符：{differences}")
        unexpected = compare_untouched(before_snap, snapshot_modelspace(scratch), authorized | created, 1e-4)
        if unexpected:
            raise RevisionError(f"检测到未授权图元发生变动，已自动回滚: {unexpected}")
    except Exception:
        checkpoint.restore()
        raise

    if not dry_run:
        out_dxf.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".revision-", dir=None if dry_run else out_dxf.parent) as folder:
        baseline = Path(folder) / "baseline.dxf"
        staged = Path(folder) / "candidate.dxf"
        try:
            shutil.copyfile(src_path, baseline)
        except OSError as exc:
            raise RevisionError("无法重新核对源图 baseline_sha256。") from exc
        if sha256_file(baseline) != baseline_sha:
            raise RevisionError("读取图纸期间 baseline_sha256 发生变化，请重新获取基线。")
        save_revision_candidate(scratch, staged)
        staged_sha = sha256_file(staged)
        ver = verify_revision_post_conditions(baseline, staged, effective_checks)
        if not ver["passed"]:
            failed_msgs = [it["detail"] for it in ver["items"] if not it["passed"]]
            raise RevisionError(f"事后重读 DXF 物理核验未通过，已拦截输出: {'；'.join(failed_msgs)}")
        # The planning document is caller-supplied. Only bytes matching the
        # pinned SHA may establish the baseline for independent readback.
        original = read_dxf_private(baseline)
        _verify_staged_scope(original, snapshot_modelspace(original), baseline, staged, authorized, additions, created)
        if sha256_file(baseline) != baseline_sha:
            raise RevisionError("核验期间基线副本 baseline_sha256 发生变化，已拦截输出。")
        if sha256_file(staged) != staged_sha:
            raise RevisionError("候选副本在核验期间发生变化，已拦截输出。")
        try:
            source_sha = sha256_file(src_path)
        except OSError as exc:
            raise RevisionError("发布前无法重新核对源图 baseline_sha256。") from exc
        if source_sha != baseline_sha:
            raise RevisionError("发布前源图 baseline_sha256 已变化，请重新获取基线。")
        if not dry_run:
            _publish_new_revision(staged, out_dxf)

    return {
        "mode": "revision",
        "action": action,
        "status": "verified" if dry_run else "applied",
        "dry_run": dry_run,
        "prompt": prompt,
        "intent_ast": ast_out.model_dump(mode="json"),
        "feedback_scope": feedback_scope,
        "applied_experience_checks": applied_experience,
        "verification": ver,
        "post_verification": ver,
        "baseline_sha256": baseline_sha,
        "new_sha256": baseline_sha if dry_run else staged_sha,
        "authorized_handles": sorted(authorized),
        "planned_additions": additions,
        "modified_handles": modified_handles,
        "output_path": None if dry_run else str(out_dxf),
        "summary_zh": f"[Dry-Run 预演通过] {summary_zh}" if dry_run else summary_zh,
    }
