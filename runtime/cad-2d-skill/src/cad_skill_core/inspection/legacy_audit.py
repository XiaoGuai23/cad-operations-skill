"""Standalone health, tampering, topology, and collision auditor & cleaner for arbitrary legacy DXF drawings.

Works on ANY external/wild DXF without requiring internal DrawingSpec or LayoutPlan files:
1. Detects tampered or manually overridden dimensions (`TAMPERED_DIMENSION_TEXT`);
2. Detects exploded fake dimensions (`EXPLODED_DIMENSION_FRAGMENT`);
3. Detects open contour micro-gaps & unclosed loops blocking CNC/laser CAM (`OPEN_CONTOUR_GAP`),
   strictly scaled to the DXF's `$INSUNITS` physical units;
4. Detects 3D-true zero-length degenerate entities (`ZERO_LENGTH_DEGENERATE`) while preserving
   vertical Z edges and extruded thickness entities;
5. Detects overlapping duplicate entities (`DUPLICATE_OVERLAPPING_ENTITY`) while preserving
   geometry at distinct Z elevations, thicknesses, and extrusion normals;
6. Detects text-contour collisions (`TEXT_GEOMETRY_COLLISION`);
7. Diagnoses missing `$INSUNITS`, Layer `0` dumping, and nested `INSERT` blocks (`LAYER_AND_UNIT_HYGIENE`);
8. Provides deterministic atomic cleanup (`clean_legacy_dxf`) with before/after verification.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
from math import cos, floor, hypot, isfinite, radians, sin
import os
from pathlib import Path
import re
import tempfile
from typing import Any

import ezdxf
from ezdxf import bbox

from cad_skill_core.revision.common import sha256_file

from .drawing_structure import inspect_drawing_structure

_NON_CONTOUR_LAYER_RE = re.compile(
    r"(?:^0_DEFPOINTS$|^DEFPOINTS$|DIM|TEXT|NOTE|ANNO|CENTER|AXIS|HATCH|FRAME|BORDER|TITLE|GRID|VIEWPORT)",
    re.IGNORECASE,
)
_DIM_LAYER_RE = re.compile(r"(?:DIM|ANNO|标注|尺寸)", re.IGNORECASE)
_MTEXT_CTRL_RE = re.compile(r"\\[A-Za-z][^;]*;|[{}]")
_LEADING_COUNT_RE = re.compile(r"^\s*\d+\s*[xX×\-]\s*")
_TOL_SUFFIX_RE = re.compile(r"(?:±|\+-|\+|-|\().*$")
_NOMINAL_NUM_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)")

# Physical millimetres per 1.0 drawing unit for standard DXF $INSUNITS codes
_DOC_UNIT_TO_MM: dict[int, float] = {
    1: 25.4,         # Inches
    2: 304.8,        # Feet
    3: 1_609_344.0,  # Miles
    4: 1.0,          # Millimeters
    5: 10.0,         # Centimeters
    6: 1000.0,       # Meters
    7: 1_000_000.0,  # Kilometers
    8: 2.54e-5,      # Microinches
    9: 0.0254,       # Mils
    10: 914.4,       # Yards
    13: 1e-3,        # Microns
    14: 100.0,       # Decimeters
}


def _mm_to_doc_units(mm_val: float, insunits: int) -> float:
    return float(mm_val) / _DOC_UNIT_TO_MM.get(int(insunits), 1.0)


def _doc_units_to_mm(doc_val: float, insunits: int) -> float:
    return float(doc_val) * _DOC_UNIT_TO_MM.get(int(insunits), 1.0)


def _quantize(val: float, quantum: float) -> int:
    return round(float(val) / max(quantum, 1e-12))


def _entity_thickness(ent: Any) -> float:
    if ent.dxf.is_supported("thickness") and ent.dxf.hasattr("thickness"):
        return float(ent.dxf.thickness)
    return 0.0


def _extrusion_key(ent: Any) -> tuple[float, float, float]:
    if ent.dxf.is_supported("extrusion") and ent.dxf.hasattr("extrusion"):
        ex = ent.dxf.extrusion
        return (round(float(ex.x), 4), round(float(ex.y), 4), round(float(ex.z), 4))
    return (0.0, 0.0, 1.0)


@dataclass(frozen=True)
class LegacyAuditIssue:
    issue_id: str
    code: str
    severity: str  # "error" | "warning" | "info"
    category: str  # "tampering" | "topology" | "degeneracy" | "duplication" | "collision" | "hygiene"
    message_zh: str
    handles: tuple[str, ...]
    location_box: tuple[float, float, float, float] | None = None
    suggestion_zh: str = ""
    measured_value: float | None = None
    displayed_value: float | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["handles"] = list(self.handles)
        payload["location_box"] = list(self.location_box) if self.location_box is not None else None
        return payload


@dataclass(frozen=True)
class LegacyAuditReport:
    dxf_path: str
    sha256: str
    insunits: int
    entity_count: int
    health_score: float
    grade: str
    status: str  # "healthy" | "warning" | "critical"
    summary: dict[str, int]
    issues: tuple[LegacyAuditIssue, ...] = field(default_factory=tuple)
    drawing_structure: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dxf_path": self.dxf_path,
            "sha256": self.sha256,
            "insunits": self.insunits,
            "entity_count": self.entity_count,
            "health_score": self.health_score,
            "grade": self.grade,
            "status": self.status,
            "summary": dict(self.summary),
            "issues": [item.to_dict() for item in self.issues],
            "drawing_structure": self.drawing_structure,
        }


def _pad_box(x0: float, y0: float, x1: float, y1: float, pad: float = 3.0) -> tuple[float, float, float, float]:
    return (
        round(min(x0, x1) - pad, 5),
        round(min(y0, y1) - pad, 5),
        round(max(x0, x1) + pad, 5),
        round(max(y0, y1) + pad, 5),
    )


def _entity_box(
    ent: Any,
    pad: float = 2.5,
    *,
    bbox_cache: bbox.Cache | None = None,
) -> tuple[float, float, float, float] | None:
    try:
        ext = bbox.extents([ent], cache=bbox_cache)
        if ext.has_data and isfinite(ext.extmin.x) and isfinite(ext.extmax.x):
            return _pad_box(float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y), pad=pad)
    except Exception:
        pass
    dt = ent.dxftype()
    if dt == "LINE":
        s, e = ent.dxf.start, ent.dxf.end
        return _pad_box(float(s.x), float(s.y), float(e.x), float(e.y), pad=pad)
    if dt in {"CIRCLE", "ARC"}:
        c = ent.dxf.center
        r = max(0.0, float(ent.dxf.radius))
        return _pad_box(float(c.x) - r, float(c.y) - r, float(c.x) + r, float(c.y) + r, pad=pad)
    if dt in {"TEXT", "MTEXT"} and ent.dxf.hasattr("insert"):
        ins = ent.dxf.insert
        return _pad_box(float(ins.x), float(ins.y), float(ins.x) + 4.0, float(ins.y) + 4.0, pad=pad)
    return None


def _parse_displayed_nominal(
    raw_text: str,
    measured_value: float | None = None,
) -> tuple[float | None, bool]:
    """Return `(nominal_value, is_thread_callout)` from an explicit dimension override string."""
    cleaned = _MTEXT_CTRL_RE.sub("", raw_text or "").strip()
    if not cleaned or cleaned == "<>":
        return None, False
    cleaned = (
        cleaned.replace("%%c", "⌀")
        .replace("%%C", "⌀")
        .replace("%%d", "°")
        .replace("%%D", "°")
        .replace("%%p", "±")
        .replace("%%P", "±")
    )
    if "<>" in cleaned:
        if measured_value is None or not isfinite(measured_value):
            return None, False
        pre, _, post = cleaned.partition("<>")
        pre_no_count = _LEADING_COUNT_RE.sub("", pre).strip()
        fmt_meas = f"{round(float(measured_value), 6):g}"
        if "." in fmt_meas and re.match(r"^\d", post):
            fmt_meas_int = str(int(round(float(measured_value))))
            cleaned = f"{pre_no_count}{fmt_meas_int}{post.replace('<>', fmt_meas_int)}".strip()
        else:
            cleaned = f"{pre_no_count}{fmt_meas}{post.replace('<>', fmt_meas)}".strip()
    else:
        cleaned = _LEADING_COUNT_RE.sub("", cleaned).strip()

    if cleaned.startswith("(") and cleaned.endswith(")") and len(cleaned) > 2:
        inner = cleaned[1:-1].strip()
        if inner and "(" not in inner and ")" not in inner:
            cleaned = inner
    is_thread = bool(re.match(r"^[Mm]\s*\d+", cleaned))
    cleaned_no_tol = _TOL_SUFFIX_RE.sub("", cleaned).strip()
    cleaned_no_prefix = re.sub(r"^(?:[⌀∅ØøΦφRrCcMm]|SR|S⌀|SΦ)\s*", "", cleaned_no_tol).strip()
    m = _NOMINAL_NUM_RE.match(cleaned_no_prefix)
    if not m:
        return None, is_thread
    val = float(m.group(1))
    return (val if isfinite(val) else None), is_thread


def _measure_true_dimension_geometry(ent: Any) -> float | None:
    """Compute true geometric distance/diameter/radius of a DIMENSION entity."""
    dtype = int(ent.dxf.get("dimtype", 0)) & 7
    dimlfac = 1.0
    if dtype not in {2, 5}:
        try:
            ovr_dstyle = (
                ent.get_acad_dstyle(ent.doc)
                if getattr(ent, "doc", None) is not None and hasattr(ent, "get_acad_dstyle")
                else {}
            )
            ovr_lf = ovr_dstyle.get("dimlfac")
            if ovr_lf is not None and isfinite(float(ovr_lf)) and abs(float(ovr_lf)) > 1e-6:
                dimlfac = abs(float(ovr_lf))
            elif hasattr(ent, "get_dim_style"):
                ds = ent.get_dim_style()
                ds_name = str(ds.dxf.get("name", "")) if ds is not None else ""
                if ds is not None and ds.dxf.hasattr("dimlfac") and not ds_name.upper().startswith("EZ"):
                    lf = float(ds.dxf.dimlfac)
                    if isfinite(lf) and abs(lf) > 1e-6:
                        dimlfac = abs(lf)
        except Exception:
            pass

    measured: float | None = None
    already_scaled = False
    try:
        gm = ent.get_measurement()
        if isinstance(gm, (int, float)) and isfinite(gm) and float(gm) > 1e-6:
            measured = float(gm)
    except Exception:
        measured = None

    if measured is None:
        if dtype in {0, 1} and ent.dxf.hasattr("defpoint2") and ent.dxf.hasattr("defpoint3"):
            p2, p3 = ent.dxf.defpoint2, ent.dxf.defpoint3
            if dtype == 1:
                measured = hypot(
                    float(p3.x) - float(p2.x),
                    float(p3.y) - float(p2.y),
                    float(p3.z) - float(p2.z),
                )
            else:
                try:
                    ocs = ent.ocs()
                    o2 = ocs.from_wcs(p2)
                    o3 = ocs.from_wcs(p3)
                    dx, dy = float(o3.x) - float(o2.x), float(o3.y) - float(o2.y)
                except Exception:
                    dx, dy = float(p3.x) - float(p2.x), float(p3.y) - float(p2.y)
                ang = radians(float(ent.dxf.get("angle", 0.0)))
                proj = abs(dx * cos(ang) + dy * sin(ang))
                measured = proj if proj > 1e-5 else hypot(dx, dy)
        elif dtype in {3, 4} and ent.dxf.hasattr("defpoint") and ent.dxf.hasattr("defpoint4"):
            p0, p4 = ent.dxf.defpoint, ent.dxf.defpoint4
            measured = hypot(
                float(p4.x) - float(p0.x),
                float(p4.y) - float(p0.y),
                float(p4.z) - float(p0.z),
            )
        elif ent.dxf.hasattr("actual_measurement"):
            am = float(ent.dxf.actual_measurement)
            if isfinite(am) and am > 1e-6:
                measured = am
                already_scaled = True

    if measured is None or measured <= 1e-6:
        return None
    return measured if already_scaled else (measured * dimlfac)


def _segment_intersects_rect(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    rx0: float,
    ry0: float,
    rx1: float,
    ry1: float,
) -> bool:
    """Liang-Barsky line segment vs axis-aligned rectangle intersection test."""
    if max(x1, x2) < rx0 or min(x1, x2) > rx1 or max(y1, y2) < ry0 or min(y1, y2) > ry1:
        return False
    dx = x2 - x1
    dy = y2 - y1
    p = (-dx, dx, -dy, dy)
    q = (x1 - rx0, rx1 - x1, y1 - ry0, ry1 - y1)
    u1, u2 = 0.0, 1.0
    for pi_v, qi_v in zip(p, q):
        if abs(pi_v) < 1e-12:
            if qi_v < 0.0:
                return False
        else:
            t = qi_v / pi_v
            if pi_v < 0.0:
                if t > u2:
                    return False
                if t > u1:
                    u1 = t
            else:
                if t < u1:
                    return False
                if t < u2:
                    u2 = t
    return u1 <= u2


def _max_insert_nesting_depth(doc: ezdxf.document.Drawing, block_name: str, seen: set[str] | None = None) -> int:
    visited = set(seen or ())
    if block_name in visited or block_name not in doc.blocks:
        return 0
    visited.add(block_name)
    blk = doc.blocks.get(block_name)
    if blk is None:
        return 0
    sub_depths = [
        1 + _max_insert_nesting_depth(doc, str(child.dxf.name), visited)
        for child in blk
        if child.dxftype() == "INSERT"
    ]
    return max(sub_depths, default=1)


def _readonly_structural_error_count(doc: ezdxf.document.Drawing) -> int:
    """Non-mutating O(N) DXF structural sanity check (never alters `dxf_doc` tables or trashcan)."""
    errs = 0
    if getattr(doc, "rootdict", None) is None:
        errs += 1
    try:
        msp = doc.modelspace()
    except Exception:
        return errs + 1
    for ent in msp:
        if ent.is_alive and not getattr(ent.dxf, "handle", None):
            errs += 1
    return errs


def audit_legacy_dxf(
    dxf_path: Path | str | Any = None,
    *,
    gap_tolerance_mm: float = 2.0,
    dim_rel_tol: float = 0.02,
    dim_abs_tol: float = 0.15,
    dxf_doc: Any | None = None,
) -> LegacyAuditReport:
    """Run standalone engineering health, tampering, topology & collision audit on any DXF file or in-memory Drawing."""
    if dxf_doc is None and dxf_path is not None and hasattr(dxf_path, "modelspace"):
        dxf_doc = dxf_path
        dxf_path = getattr(dxf_doc, "filename", None)

    if dxf_doc is not None:
        doc = dxf_doc
        if dxf_path is not None and str(dxf_path) != "":
            cand_p = Path(dxf_path).expanduser()
            if cand_p.is_file():
                resolved_p = cand_p.resolve()
                resolved_str = str(resolved_p)
                digest = sha256_file(resolved_p)
            else:
                resolved_str = str(cand_p)
                digest = hashlib.sha256(f"in-memory:{resolved_str}:{len(doc.entitydb)}".encode("utf-8")).hexdigest()
        else:
            doc_fn = getattr(doc, "filename", None)
            if doc_fn and Path(doc_fn).expanduser().is_file():
                resolved_p = Path(doc_fn).expanduser().resolve()
                resolved_str = str(resolved_p)
                digest = sha256_file(resolved_p)
            else:
                resolved_str = str(doc_fn or "<in_memory_dxf>")
                digest = hashlib.sha256(f"in-memory:{len(doc.entitydb)}".encode("utf-8")).hexdigest()
        # Preserve caller's read-only `dxf_doc` state completely (avoid mutating `doc.audit()`)
        use_readonly_check = True
        structural_err_cnt = 0
    else:
        if dxf_path is None or str(dxf_path) == "":
            raise ValueError("dxf_path or dxf_doc must be provided")
        resolved_p = Path(dxf_path).expanduser().resolve(strict=True)
        resolved_str = str(resolved_p)
        digest = sha256_file(resolved_p)
        doc = ezdxf.readfile(resolved_p)
        if len(doc.entitydb) <= 2000:
            use_readonly_check = False
            structural_err_cnt = len(doc.audit().errors)
        else:
            use_readonly_check = True
            structural_err_cnt = 0

    drawing_structure = inspect_drawing_structure(doc)
    if use_readonly_check and getattr(doc, "rootdict", None) is None:
        structural_err_cnt += 1
    try:
        msp = doc.modelspace()
        entities = [e for e in msp if e.is_alive]
        if use_readonly_check:
            for e_chk in entities:
                if not getattr(e_chk.dxf, "handle", None):
                    structural_err_cnt += 1
    except Exception:
        entities = []
        structural_err_cnt += 1
    bbox_cache = bbox.Cache()

    insunits = int(getattr(doc, "units", 0) or 0)
    gap_tol_doc = _mm_to_doc_units(gap_tolerance_mm, insunits)
    degen_tol_doc = _mm_to_doc_units(1e-4, insunits)
    coord_q = _mm_to_doc_units(1e-3, insunits)
    text_q = _mm_to_doc_units(1e-2, insunits)
    snap_q = _mm_to_doc_units(0.002, insunits)
    pad_doc = _mm_to_doc_units(3.0, insunits)
    dim_abs_doc = _mm_to_doc_units(dim_abs_tol, insunits)

    issues: list[LegacyAuditIssue] = []

    def _emit(
        code: str,
        severity: str,
        category: str,
        message_zh: str,
        handles: list[str] | tuple[str, ...],
        location_box: tuple[float, float, float, float] | None = None,
        suggestion_zh: str = "",
        measured_value: float | None = None,
        displayed_value: float | None = None,
    ) -> None:
        idx = len(issues) + 1
        issues.append(
            LegacyAuditIssue(
                issue_id=f"LEG-{idx:03d}",
                code=code,
                severity=severity,
                category=category,
                message_zh=message_zh,
                handles=tuple(str(h).upper() for h in handles if h),
                location_box=location_box,
                suggestion_zh=suggestion_zh,
                measured_value=round(measured_value, 5) if measured_value is not None else None,
                displayed_value=round(displayed_value, 5) if displayed_value is not None else None,
            )
        )

    if structural_err_cnt > 0:
        _emit(
            "DXF_STRUCTURAL_ERROR",
            "error",
            "hygiene",
            f"DXF 底层结构审计检出 {structural_err_cnt} 处句柄或表记录损坏",
            (),
            suggestion_zh="建议先执行结构修复或重新导出标准 R2018 DXF。",
        )

    # ------------------------------------------------------------------
    # 1. Layer, Unit & Block Hygiene
    # ------------------------------------------------------------------
    if insunits == 0:
        _emit(
            "UNITLESS_DRAWING",
            "warning",
            "hygiene",
            "图纸未设置物理单位（$INSUNITS = 0），跨软件导入或英制/公制混用极易导致比例失真",
            (),
            suggestion_zh="建议将 $INSUNITS 显式归一化为 4（毫米 mm）。",
        )

    layer0_count = 0
    inserts: list[Any] = []
    dimensions_list: list[Any] = []
    solids_list: list[Any] = []
    all_lines: list[Any] = []
    text_entities: list[Any] = []
    for e in entities:
        if str(e.dxf.get("layer", "0")) == "0":
            layer0_count += 1
        dt_e = e.dxftype()
        if dt_e == "LINE":
            all_lines.append(e)
        elif dt_e in {"TEXT", "MTEXT"}:
            text_entities.append(e)
        elif dt_e == "INSERT":
            inserts.append(e)
        elif dt_e == "DIMENSION":
            dimensions_list.append(e)
        elif dt_e == "SOLID":
            solids_list.append(e)

    if len(entities) >= 6 and layer0_count / len(entities) >= 0.80:
        _emit(
            "LAYER_ZERO_DUMPING",
            "warning",
            "hygiene",
            f"共 {layer0_count}/{len(entities)} 个图元（{layer0_count * 100 // len(entities)}%）全部堆叠在默认 0 图层，缺少轮廓/中心线/尺寸分层",
            tuple(str(e.dxf.handle) for e in entities[:6]),
            suggestion_zh="建议按 GB/T 图层规范拆分 OUTLINE、CENTER、DIM、TEXT、HATCH。",
        )

    deep_inserts: list[tuple[Any, int]] = []
    for ins in inserts:
        bname = str(ins.dxf.get("name", ""))
        if bname.startswith("*"):
            continue
        depth = _max_insert_nesting_depth(doc, bname)
        if depth >= 2:
            deep_inserts.append((ins, depth))
    if deep_inserts:
        top_ins, max_d = max(deep_inserts, key=lambda item: item[1])
        _emit(
            "NESTED_BLOCK_REFERENCE",
            "warning",
            "hygiene",
            f"检测到 {len(deep_inserts)} 处多层嵌套块引用（最深 {max_d} 层，块名 {top_ins.dxf.name!r}），可能导致下游审图与 CAM 漏读内部轮廓",
            tuple(str(i.dxf.handle) for i, _ in deep_inserts[:6]),
            location_box=_entity_box(top_ins, pad=pad_doc, bbox_cache=bbox_cache),
            suggestion_zh="建议对多层嵌套图块执行受控展开或统一块基点与单位。",
        )

    # ------------------------------------------------------------------
    # 2. Tampered Dimensions & Exploded Fake Dimensions
    # ------------------------------------------------------------------
    for ent in dimensions_list:
        raw_txt = str(ent.dxf.get("text", "")).strip()
        if not raw_txt or raw_txt == "<>":
            continue
        true_val = _measure_true_dimension_geometry(ent)
        if true_val is None:
            continue
        disp_val, is_thread = _parse_displayed_nominal(raw_txt, measured_value=true_val)
        if disp_val is None:
            continue
        if is_thread and 0.72 * disp_val <= true_val <= 1.05 * disp_val:
            continue
        allowed_diff = max(dim_abs_doc, abs(disp_val) * dim_rel_tol)
        if abs(disp_val - true_val) > allowed_diff:
            _emit(
                "TAMPERED_DIMENSION_TEXT",
                "error",
                "tampering",
                f"篡改尺寸告警：标注 #{ent.dxf.handle} 显示文字为「{raw_txt}」（标称 {disp_val:g}），但几何实测值为 {true_val:.3f}（偏差 {abs(disp_val - true_val):.3f}）",
                (str(ent.dxf.handle),),
                location_box=_entity_box(ent, pad=pad_doc * 1.3, bbox_cache=bbox_cache),
                suggestion_zh="请核对是否人为手动改写了尺寸文字而未同步修改几何图形（假尺寸高危隐患）！",
                measured_value=true_val,
                displayed_value=disp_val,
            )

    # Detect exploded dimensions: numeric TEXT near a LINE accompanied by small SOLID arrowheads or on DIM layer
    arrow_min_doc = _mm_to_doc_units(0.8, insunits)
    arrow_max_doc = _mm_to_doc_units(12.0, insunits)
    arrow_near_doc = _mm_to_doc_units(6.0, insunits)
    text_near_doc = _mm_to_doc_units(8.5, insunits)
    min_dim_line_doc = _mm_to_doc_units(3.0, insunits)

    arrow_tips: list[tuple[float, float, str]] = []
    for sol in solids_list:
        if _entity_box(sol, pad=0.0, bbox_cache=bbox_cache) is None:
            continue
        pts = [getattr(sol.dxf, k) for k in ("vtx0", "vtx1", "vtx2", "vtx3") if sol.dxf.hasattr(k)]
        if len(pts) >= 3:
            xs = [float(p.x) for p in pts]
            ys = [float(p.y) for p in pts]
            span = hypot(max(xs) - min(xs), max(ys) - min(ys))
            if arrow_min_doc <= span <= arrow_max_doc:
                arrow_tips.append((sum(xs) / len(xs), sum(ys) / len(ys), str(sol.dxf.handle)))

    cand_num_texts: list[tuple[Any, str, float, float, float, float, bool]] = []
    for txt_ent in text_entities:
        raw_t = (
            str(txt_ent.dxf.get("text", "")).strip()
            if txt_ent.dxftype() == "TEXT"
            else txt_ent.plain_text().strip()
        )
        if not raw_t or len(raw_t) > 18:
            continue
        disp_v, _ = _parse_displayed_nominal(raw_t)
        if disp_v is None:
            continue
        t_ins = (
            (txt_ent.get_placement()[1] or txt_ent.dxf.insert)
            if txt_ent.dxftype() == "TEXT"
            else txt_ent.dxf.insert
        )
        tx, ty, tz = float(t_ins.x), float(t_ins.y), float(t_ins.z)
        t_is_dim_lyr = _DIM_LAYER_RE.search(str(txt_ent.dxf.get("layer", "0"))) is not None
        cand_num_texts.append((txt_ent, raw_t, disp_v, tx, ty, tz, t_is_dim_lyr))

    if cand_num_texts and all_lines and (arrow_tips or any(it[6] for it in cand_num_texts)):
        t_cell = max(text_near_doc * (1.0 + 1e-7), 1e-6)
        line_mid_grid: dict[tuple[int, int], list[tuple[int, Any, float, float, float, float, float, float, float, float, bool]]] = {}
        for ln_idx, ln in enumerate(all_lines):
            s, e = ln.dxf.start, ln.dxf.end
            x1, y1, z1 = float(s.x), float(s.y), float(s.z)
            x2, y2, z2 = float(e.x), float(e.y), float(e.z)
            seg_len = hypot(x2 - x1, y2 - y1, z2 - z1)
            if seg_len <= min_dim_line_doc:
                continue
            mx, my = 0.5 * (x1 + x2), 0.5 * (y1 + y2)
            mz = 0.5 * (z1 + z2)
            ln_is_dim = _DIM_LAYER_RE.search(str(ln.dxf.get("layer", "0"))) is not None
            if not arrow_tips and not ln_is_dim:
                continue
            gk = (floor(mx / t_cell), floor(my / t_cell))
            line_mid_grid.setdefault(gk, []).append((ln_idx, ln, x1, y1, x2, y2, mx, my, mz, seg_len, ln_is_dim))

        if line_mid_grid:
            for txt_ent, raw_t, disp_v, tx, ty, tz, t_is_dim_lyr in cand_num_texts:
                if not arrow_tips and not t_is_dim_lyr:
                    continue
                tcx, tcy = floor(tx / t_cell), floor(ty / t_cell)
                near_cands: list[tuple[int, Any, float, float, float, float, float, float, float, float, bool]] = []
                for dx_l in (-1, 0, 1):
                    for dy_l in (-1, 0, 1):
                        b_ln = line_mid_grid.get((tcx + dx_l, tcy + dy_l))
                        if b_ln:
                            near_cands.extend(b_ln)
                if not near_cands:
                    continue
                near_cands.sort(key=lambda item: item[0])
                for _, ln, x1, y1, x2, y2, mx, my, mz, seg_len, ln_is_dim in near_cands:
                    if abs(tz - mz) > text_near_doc:
                        continue
                    if hypot(tx - mx, ty - my) > text_near_doc:
                        continue
                    near_arrows = (
                        [
                            ah
                            for ax, ay, ah in arrow_tips
                            if min(hypot(ax - x1, ay - y1), hypot(ax - x2, ay - y2)) <= arrow_near_doc
                        ]
                        if arrow_tips
                        else []
                    )
                    is_dim_like = bool(near_arrows) or (ln_is_dim and t_is_dim_lyr)
                    if not is_dim_like:
                        continue
                    involved = [str(txt_ent.dxf.handle), str(ln.dxf.handle), *near_arrows[:2]]
                    comb_box = _pad_box(min(x1, x2, tx), min(y1, y2, ty), max(x1, x2, tx), max(y1, y2, ty), pad=pad_doc)
                    _emit(
                        "EXPLODED_DIMENSION_FRAGMENT",
                        "warning",
                        "hygiene",
                        f"检测到炸开的散落尺寸标注（文字「{raw_t}」与独立线段 #{ln.dxf.handle} 分离，失去关联性）",
                        involved,
                        location_box=comb_box,
                        suggestion_zh="建议替换为原生关联 DIMENSION 标注，避免改图时尺寸与图形脱节。",
                        measured_value=seg_len,
                        displayed_value=disp_v,
                    )
                    if abs(disp_v - seg_len) > max(_mm_to_doc_units(0.5, insunits), abs(disp_v) * 0.03):
                        _emit(
                            "TAMPERED_DIMENSION_TEXT",
                            "error",
                            "tampering",
                            f"炸开假尺寸告警：散落文字 #{txt_ent.dxf.handle} 标称「{raw_t}」（{disp_v:g}），但对应尺寸线 #{ln.dxf.handle} 实测长度为 {seg_len:.3f}",
                            involved,
                            location_box=comb_box,
                            suggestion_zh="散落标注数值与实测线段长度严重不符，请立即复核真实设计尺寸！",
                            measured_value=seg_len,
                            displayed_value=disp_v,
                        )
                    break

    # ------------------------------------------------------------------
    # 3. 3D-Aware Zero-Length Entities & Elevation-Preserving Duplicates
    # ------------------------------------------------------------------
    seen_lines: dict[tuple[Any, ...], str] = {}
    seen_circles: dict[tuple[Any, ...], str] = {}
    seen_texts: dict[tuple[Any, ...], str] = {}
    # (x1, y1, z1, x2, y2, z2, handle, layer)
    contour_segments: list[tuple[float, float, float, float, float, float, str, str]] = []
    geom_segs_for_collision: list[tuple[float, float, float, float, float, str]] = []
    collect_coll_segs = len(text_entities) > 0
    non_contour_lyr_cache: dict[str, bool] = {}
    inv_coord_q = 1.0 / max(coord_q, 1e-12)
    inv_text_q = 1.0 / max(text_q, 1e-12)
    inv_snap_q = 1.0 / max(snap_q, 1e-12)
    default_ext_k = (0.0, 0.0, 1.0)

    def _is_non_contour_lyr(l_name: str) -> bool:
        res_l = non_contour_lyr_cache.get(l_name)
        if res_l is None:
            res_l = _NON_CONTOUR_LAYER_RE.search(l_name) is not None
            non_contour_lyr_cache[l_name] = res_l
        return res_l

    for ent in entities:
        dt = ent.dxftype()
        dxf_ns = ent.dxf
        eh = str(dxf_ns.handle).upper()
        lyr = str(dxf_ns.layer) if dxf_ns.hasattr("layer") else "0"
        thick = float(dxf_ns.thickness) if dxf_ns.hasattr("thickness") else 0.0
        if dxf_ns.hasattr("extrusion"):
            ex_v = dxf_ns.extrusion
            ext_k = (round(float(ex_v.x), 4), round(float(ex_v.y), 4), round(float(ex_v.z), 4))
        else:
            ext_k = default_ext_k

        if dt == "LINE":
            s, e = dxf_ns.start, dxf_ns.end
            x1, y1, z1 = float(s.x), float(s.y), float(s.z)
            x2, y2, z2 = float(e.x), float(e.y), float(e.z)
            is_nc = _is_non_contour_lyr(lyr)
            if collect_coll_segs and (not is_nc or lyr == "0") and abs(z1 - z2) <= gap_tol_doc:
                geom_segs_for_collision.append((x1, y1, x2, y2, 0.5 * (z1 + z2), eh))
            seg_len_3d = hypot(x2 - x1, y2 - y1, z2 - z1)
            if seg_len_3d <= degen_tol_doc and abs(thick) <= degen_tol_doc:
                _emit(
                    "ZERO_LENGTH_DEGENERATE",
                    "warning",
                    "degeneracy",
                    f"零长退化直线 #{eh}（图层 {lyr}，坐标 ({x1:.3f}, {y1:.3f}, {z1:.3f})，三维长度 {seg_len_3d:.6f}）",
                    (eh,),
                    location_box=_pad_box(x1, y1, x2, y2, pad=pad_doc),
                    suggestion_zh="可使用自动清洗移除零长退化线段。",
                )
                continue
            p_a = (round(x1 * inv_coord_q), round(y1 * inv_coord_q), round(z1 * inv_coord_q))
            p_b = (round(x2 * inv_coord_q), round(y2 * inv_coord_q), round(z2 * inv_coord_q))
            canon_key = (
                lyr.upper(),
                p_a if p_a <= p_b else p_b,
                p_b if p_a <= p_b else p_a,
                round(thick * inv_coord_q),
                ext_k,
            )
            if canon_key in seen_lines:
                first_h = seen_lines[canon_key]
                _emit(
                    "DUPLICATE_OVERLAPPING_ENTITY",
                    "warning",
                    "duplication",
                    f"重叠重线 #{eh} 与 #{first_h} 完全重合（图层 {lyr}，长度 {seg_len_3d:.3f}）",
                    (first_h, eh),
                    location_box=_pad_box(x1, y1, x2, y2, pad=pad_doc),
                    suggestion_zh="重线会导致激光切割二次烧蚀或审图计数异常，建议去重清洗。",
                )
            else:
                seen_lines[canon_key] = eh
                if not is_nc and hypot(x2 - x1, y2 - y1) > degen_tol_doc:
                    contour_segments.append((x1, y1, z1, x2, y2, z2, eh, lyr))

        elif dt in {"CIRCLE", "ARC"}:
            c = dxf_ns.center
            cx, cy, cz = float(c.x), float(c.y), float(c.z)
            r = float(dxf_ns.radius)
            if r <= degen_tol_doc:
                _emit(
                    "ZERO_LENGTH_DEGENERATE",
                    "warning",
                    "degeneracy",
                    f"退化零半径{('圆' if dt == 'CIRCLE' else '圆弧')} #{eh}（圆心 ({cx:.3f}, {cy:.3f}, {cz:.3f})，半径 {r:.6f}）",
                    (eh,),
                    location_box=_pad_box(cx, cy, cx, cy, pad=pad_doc),
                    suggestion_zh="建议移除退化圆/圆弧。",
                )
                continue
            if dt == "CIRCLE":
                ckey = (
                    lyr.upper(),
                    round(cx * inv_coord_q),
                    round(cy * inv_coord_q),
                    round(cz * inv_coord_q),
                    round(r * inv_coord_q),
                    round(thick * inv_coord_q),
                    ext_k,
                )
                if ckey in seen_circles:
                    first_h = seen_circles[ckey]
                    _emit(
                        "DUPLICATE_OVERLAPPING_ENTITY",
                        "warning",
                        "duplication",
                        f"重复同心同高程等径圆 #{eh} 与 #{first_h} 完全叠放（圆心 ({cx:.2f}, {cy:.2f}, {cz:.2f})，⌀{2 * r:.2f}）",
                        (first_h, eh),
                        location_box=_pad_box(cx - r, cy - r, cx + r, cy + r, pad=pad_doc),
                        suggestion_zh="建议去重保留单个圆图元。",
                    )
                else:
                    seen_circles[ckey] = eh
            elif not _is_non_contour_lyr(lyr):
                sa = radians(float(dxf_ns.start_angle))
                ea = radians(float(dxf_ns.end_angle))
                ax1, ay1 = cx + r * cos(sa), cy + r * sin(sa)
                ax2, ay2 = cx + r * cos(ea), cy + r * sin(ea)
                if ext_k == default_ext_k:
                    contour_segments.append((ax1, ay1, cz, ax2, ay2, cz, eh, lyr))
                else:
                    ocs = ent.ocs()
                    w1 = ocs.to_wcs((ax1, ay1, cz))
                    w2 = ocs.to_wcs((ax2, ay2, cz))
                    contour_segments.append(
                        (float(w1.x), float(w1.y), float(w1.z), float(w2.x), float(w2.y), float(w2.z), eh, lyr)
                    )

        elif dt == "LWPOLYLINE":
            elev = float(dxf_ns.get("elevation", 0.0))
            pts = [(float(x), float(y)) for x, y in ent.get_points("xy")]
            is_nc_p = _is_non_contour_lyr(lyr)
            if collect_coll_segs and (not is_nc_p or lyr == "0"):
                cnt_c = len(pts) if ent.closed else max(0, len(pts) - 1)
                for idx_p in range(cnt_c):
                    p0_c, p1_c = pts[idx_p], pts[(idx_p + 1) % len(pts)]
                    geom_segs_for_collision.append((p0_c[0], p0_c[1], p1_c[0], p1_c[1], elev, eh))
            ocs = ent.ocs()
            if len(pts) < 2 and abs(thick) <= degen_tol_doc:
                px, py = pts[0] if pts else (0.0, 0.0)
                wp = ocs.to_wcs((px, py, elev))
                _emit(
                    "ZERO_LENGTH_DEGENERATE",
                    "warning",
                    "degeneracy",
                    f"退化单顶点多段线 #{eh}（顶点数 {len(pts)}）",
                    (eh,),
                    location_box=_pad_box(float(wp.x), float(wp.y), float(wp.x), float(wp.y), pad=pad_doc),
                    suggestion_zh="建议删除退化多段线。",
                )
                continue
            path_len = sum(hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]) for i in range(max(0, len(pts) - 1)))
            if path_len <= degen_tol_doc and abs(thick) <= degen_tol_doc:
                px, py = pts[0] if pts else (0.0, 0.0)
                wp = ocs.to_wcs((px, py, elev))
                _emit(
                    "ZERO_LENGTH_DEGENERATE",
                    "warning",
                    "degeneracy",
                    f"零长退化多段线 #{eh}（总长 {path_len:.6f}）",
                    (eh,),
                    location_box=_pad_box(float(wp.x), float(wp.y), float(wp.x), float(wp.y), pad=pad_doc),
                    suggestion_zh="建议删除退化多段线。",
                )
                continue
            if not is_nc_p and len(pts) >= 2:
                if not ent.closed and len(pts) >= 3:
                    close_gap = hypot(pts[-1][0] - pts[0][0], pts[-1][1] - pts[0][1])
                    w0 = ocs.to_wcs((pts[0][0], pts[0][1], elev))
                    wl = ocs.to_wcs((pts[-1][0], pts[-1][1], elev))
                    if degen_tol_doc < close_gap <= gap_tol_doc:
                        gap_mm = _doc_units_to_mm(close_gap, insunits)
                        _emit(
                            "OPEN_CONTOUR_GAP",
                            "error",
                            "topology",
                            f"轮廓多段线 #{eh} 首尾未闭合，存在 {gap_mm:.3f} mm 微小断口",
                            (eh,),
                            location_box=_pad_box(float(wl.x), float(wl.y), float(w0.x), float(w0.y), pad=pad_doc),
                            suggestion_zh="下料/CNC 编程要求闭合外轮廓，建议闭合多段线首尾微缝。",
                            measured_value=close_gap,
                        )
                    elif close_gap > gap_tol_doc:
                        contour_segments.append(
                            (float(w0.x), float(w0.y), float(w0.z), float(wl.x), float(wl.y), float(wl.z), eh, lyr)
                        )
                elif not ent.closed and len(pts) == 2:
                    w0 = ocs.to_wcs((pts[0][0], pts[0][1], elev))
                    w1 = ocs.to_wcs((pts[1][0], pts[1][1], elev))
                    contour_segments.append(
                        (float(w0.x), float(w0.y), float(w0.z), float(w1.x), float(w1.y), float(w1.z), eh, lyr)
                    )

        elif dt in {"TEXT", "MTEXT"}:
            txt_s = str(dxf_ns.get("text", "")).strip() if dt == "TEXT" else ent.plain_text().strip()
            ins = (ent.get_placement()[1] or dxf_ns.insert) if dt == "TEXT" else dxf_ns.insert
            tx, ty, tz = float(ins.x), float(ins.y), float(ins.z)
            if not txt_s:
                _emit(
                    "ZERO_LENGTH_DEGENERATE",
                    "info",
                    "degeneracy",
                    f"空白文字图元 #{eh}（坐标 ({tx:.2f}, {ty:.2f})）",
                    (eh,),
                    location_box=_pad_box(tx, ty, tx + pad_doc, ty + pad_doc, pad=pad_doc),
                    suggestion_zh="建议清理无内容空白文字。",
                )
                continue
            h_val = float(dxf_ns.get("height" if dt == "TEXT" else "char_height", 3.5))
            rot_val = round(float(dxf_ns.get("rotation", 0.0)), 2)
            tkey = (
                lyr.upper(),
                round(tx * inv_text_q),
                round(ty * inv_text_q),
                round(tz * inv_text_q),
                round(h_val * inv_coord_q),
                rot_val,
                txt_s,
            )
            if tkey in seen_texts:
                first_h = seen_texts[tkey]
                _emit(
                    "DUPLICATE_OVERLAPPING_ENTITY",
                    "warning",
                    "duplication",
                    f"重复叠放文字 #{eh} 与 #{first_h}（「{txt_s}」在 ({tx:.2f}, {ty:.2f}, {tz:.2f}) 完全重叠）",
                    (first_h, eh),
                    location_box=_pad_box(tx, ty, tx + pad_doc * 2.0, ty + pad_doc, pad=pad_doc),
                    suggestion_zh="建议删除重复叠放文字。",
                )
            else:
                seen_texts[tkey] = eh

    # ------------------------------------------------------------------
    # 4. 3D- & Unit-Aware Open Contour Endpoint Graph Micro-Gap Analysis
    # ------------------------------------------------------------------
    node_buckets: dict[tuple[int, int, int], list[tuple[float, float, float, str, str]]] = {}
    for x1, y1, z1, x2, y2, z2, eh, lyr in contour_segments:
        for px, py, pz in ((x1, y1, z1), (x2, y2, z2)):
            key = (round(px * inv_snap_q), round(py * inv_snap_q), round(pz * inv_snap_q))
            node_buckets.setdefault(key, []).append((px, py, pz, eh, lyr))

    dangling_nodes: list[tuple[float, float, float, str, str]] = [
        items[0] for items in node_buckets.values() if len(items) == 1
    ]
    reported_gap_pairs: set[tuple[str, str]] = set()
    if len(dangling_nodes) >= 2 and gap_tol_doc > degen_tol_doc:
        # O(M) 3D uniform spatial hash grid (`3x3x3 = 27` neighbor cells), 100% deterministic parity with O(M^2) scan
        cell_size = max(gap_tol_doc, 1e-6) * (1.0 + 1e-12)
        gap_tol_sq = gap_tol_doc * gap_tol_doc * (1.0 + 1e-11)
        grid_3d: dict[tuple[int, int, int], list[tuple[int, float, float, float, str]]] = {}
        distinct_cz: set[int] = set()
        node_cells: list[tuple[int, int, int]] = []
        for idx_n, (px, py, pz, ha, _) in enumerate(dangling_nodes):
            ck_n = (floor(px / cell_size), floor(py / cell_size), floor(pz / cell_size))
            node_cells.append(ck_n)
            distinct_cz.add(ck_n[2])
            grid_3d.setdefault(ck_n, []).append((idx_n, px, py, pz, ha))

        single_z_plane = len(distinct_cz) == 1
        for i, (px, py, pz, ha, _) in enumerate(dangling_nodes):
            cx_i, cy_i, cz_i = node_cells[i]
            z_neighbors = (cz_i,) if single_z_plane else tuple(zn for zn in (cz_i - 1, cz_i, cz_i + 1) if zn in distinct_cz)
            best_j = -1
            best_d = gap_tol_doc + 1.0
            for dx_c in (-1, 0, 1):
                nx_c = cx_i + dx_c
                for dy_c in (-1, 0, 1):
                    ny_c = cy_i + dy_c
                    for nz_c in z_neighbors:
                        bucket_c = grid_3d.get((nx_c, ny_c, nz_c))
                        if not bucket_c:
                            continue
                        for j, qx, qy, qz, hb in bucket_c:
                            if j <= i or ha == hb:
                                continue
                            ddx = qx - px
                            ddy = qy - py
                            ddz = qz - pz
                            if ddx * ddx + ddy * ddy + ddz * ddz > gap_tol_sq:
                                continue
                            d = hypot(ddx, ddy, ddz)
                            if degen_tol_doc < d <= gap_tol_doc and (d < best_d or (d == best_d and j < best_j)):
                                best_d = d
                                best_j = j
            if best_j >= 0:
                qx, qy, qz, hb, _ = dangling_nodes[best_j]
                pair_key = (min(ha, hb), max(ha, hb))
                if pair_key not in reported_gap_pairs:
                    reported_gap_pairs.add(pair_key)
                    gap_mm = _doc_units_to_mm(best_d, insunits)
                    _emit(
                        "OPEN_CONTOUR_GAP",
                        "error",
                        "topology",
                        f"轮廓断线微缝：图元 #{ha} 与 #{hb} 端点未闭合，间距 {gap_mm:.3f} mm",
                        (ha, hb),
                        location_box=_pad_box(px, py, qx, qy, pad=pad_doc),
                        suggestion_zh="肉眼不易察觉的轮廓断口会导致填充溢出或激光切割中断，建议执行微缝自动吸附闭合。",
                        measured_value=best_d,
                    )

    # ------------------------------------------------------------------
    # 5. Text-Geometry Collision (Same Elevation Plane)
    # ------------------------------------------------------------------
    min_box_doc = _mm_to_doc_units(1.2, insunits)
    cand_coll_texts: list[tuple[Any, str, str, float, float, float]] = []
    for txt_ent in text_entities:
        dt = txt_ent.dxftype()
        rot = abs(float(txt_ent.dxf.get("rotation", 0.0))) % 180.0
        if rot > 8.0 and abs(rot - 180.0) > 8.0:
            continue
        txt_s = str(txt_ent.dxf.get("text", "")).strip() if dt == "TEXT" else txt_ent.plain_text().strip()
        if len(txt_s) < 2:
            continue
        ins_pt = (txt_ent.get_placement()[1] or txt_ent.dxf.insert) if dt == "TEXT" else txt_ent.dxf.insert
        cand_coll_texts.append((txt_ent, dt, txt_s, float(ins_pt.x), float(ins_pt.y), float(ins_pt.z)))

    if cand_coll_texts and geom_segs_for_collision:
        if geom_segs_for_collision:
            seg_cell = max(_mm_to_doc_units(25.0, insunits), 1e-3)
            seg_grid: dict[tuple[int, int], list[int]] = {}
            oversized_seg_idxs: list[int] = []
            for s_idx, (gx1, gy1, gx2, gy2, _, _) in enumerate(geom_segs_for_collision):
                sx0, sx1 = (gx1, gx2) if gx1 <= gx2 else (gx2, gx1)
                sy0, sy1 = (gy1, gy2) if gy1 <= gy2 else (gy2, gy1)
                c0x, c1x = floor(sx0 / seg_cell), floor(sx1 / seg_cell)
                c0y, c1y = floor(sy0 / seg_cell), floor(sy1 / seg_cell)
                if (c1x - c0x + 1) * (c1y - c0y + 1) > 64:
                    oversized_seg_idxs.append(s_idx)
                else:
                    for gx_c in range(c0x, c1x + 1):
                        for gy_c in range(c0y, c1y + 1):
                            seg_grid.setdefault((gx_c, gy_c), []).append(s_idx)

            def _gather_seg_idxs(rx0: float, ry0: float, rx1: float, ry1: float) -> list[int]:
                q0x, q1x = floor(rx0 / seg_cell), floor(rx1 / seg_cell)
                q0y, q1y = floor(ry0 / seg_cell), floor(ry1 / seg_cell)
                if (q1x - q0x + 1) * (q1y - q0y + 1) > 256:
                    return list(range(len(geom_segs_for_collision)))
                hit_set: set[int] = set(oversized_seg_idxs)
                for qx_c in range(q0x, q1x + 1):
                    for qy_c in range(q0y, q1y + 1):
                        b_s = seg_grid.get((qx_c, qy_c))
                        if b_s:
                            hit_set.update(b_s)
                return sorted(hit_set) if hit_set else []

            for txt_ent, dt, txt_s, tx_p, ty_p, tz in cand_coll_texts:
                dxf_t = txt_ent.dxf
                th = str(dxf_t.handle).upper()
                # Conservative O(1) outer box + Liang-Barsky segment check before invoking font-layout `bbox.extents`
                h_est = max(float(dxf_t.get("height" if dt == "TEXT" else "char_height", 3.5) or 3.5), 1e-3)
                w_fac = max(float(dxf_t.get("width", 1.0) or 1.0), 1.0) if dt == "TEXT" else 1.0
                rot_raw = abs(float(dxf_t.get("rotation", 0.0) or 0.0)) % 360.0
                if (
                    dt == "TEXT"
                    and rot_raw <= 1e-4
                    and int(dxf_t.get("halign", 0) or 0) == 0
                    and int(dxf_t.get("valign", 0) or 0) == 0
                    and float(dxf_t.get("oblique", 0.0) or 0.0) == 0.0
                ):
                    tw_sup = h_est * w_fac * (sum(1.25 if ord(ch) > 127 else 0.95 for ch in txt_s) + 0.5)
                    ox0, oy0, ox1, oy1 = tx_p - 0.25 * h_est, ty_p - 0.45 * h_est, tx_p + tw_sup, ty_p + 1.25 * h_est
                else:
                    n_lines_est = txt_s.count("\n") + 1
                    reach_x = max(
                        h_est * (len(txt_s) * 1.4 + 4.0) * w_fac,
                        float(dxf_t.get("width", 0.0) or 0.0) * 1.2 if dt == "MTEXT" else 0.0,
                        _mm_to_doc_units(12.0, insunits),
                    )
                    reach_y = max(h_est * (n_lines_est * 2.2 + 2.0), _mm_to_doc_units(8.0, insunits))
                    ox0, oy0, ox1, oy1 = tx_p - reach_x, ty_p - reach_y, tx_p + reach_x, ty_p + reach_y
                    if dt == "TEXT" and dxf_t.hasattr("insert"):
                        raw_i = dxf_t.insert
                        ox0 = min(ox0, float(raw_i.x) - reach_x)
                        ox1 = max(ox1, float(raw_i.x) + reach_x)
                        oy0 = min(oy0, float(raw_i.y) - reach_y)
                        oy1 = max(oy1, float(raw_i.y) + reach_y)

                broad_cands = _gather_seg_idxs(ox0, oy0, ox1, oy1)
                has_broad_hit = False
                for s_idx in broad_cands:
                    gx1, gy1, gx2, gy2, gz, gh = geom_segs_for_collision[s_idx]
                    if gh == th or abs(gz - tz) > gap_tol_doc:
                        continue
                    if _segment_intersects_rect(gx1, gy1, gx2, gy2, ox0, oy0, ox1, oy1):
                        has_broad_hit = True
                        break
                if not has_broad_hit:
                    continue

                raw_box = _entity_box(txt_ent, pad=0.0, bbox_cache=bbox_cache)
                if raw_box is None:
                    continue
                bx0, by0, bx1, by1 = raw_box
                bw, bh = bx1 - bx0, by1 - by0
                if bw <= min_box_doc or bh <= min_box_doc:
                    continue
                ix0, iy0 = bx0 + bw * 0.18, by0 + bh * 0.20
                ix1, iy1 = bx1 - bw * 0.18, by1 - bh * 0.20
                narrow_cands = _gather_seg_idxs(ix0, iy0, ix1, iy1)
                for s_idx in narrow_cands:
                    gx1, gy1, gx2, gy2, gz, gh = geom_segs_for_collision[s_idx]
                    if gh == th or abs(gz - tz) > gap_tol_doc:
                        continue
                    if _segment_intersects_rect(gx1, gy1, gx2, gy2, ix0, iy0, ix1, iy1):
                        _emit(
                            "TEXT_GEOMETRY_COLLISION",
                            "warning",
                            "collision",
                            f"文字压线：文字 #{th}（「{txt_s[:18]}」）与轮廓线 #{gh} 发生穿过干涉",
                            (th, gh),
                            location_box=_pad_box(bx0, by0, bx1, by1, pad=pad_doc),
                            suggestion_zh="建议平移文字避让轮廓线或开启背景遮罩。",
                        )
                        break

    # ------------------------------------------------------------------
    # 6. Compute Overall Health Score & Grade
    # ------------------------------------------------------------------
    err_cnt = sum(1 for i in issues if i.severity == "error")
    warn_cnt = sum(1 for i in issues if i.severity == "warning")
    info_cnt = sum(1 for i in issues if i.severity == "info")

    penalty = err_cnt * 22.0 + warn_cnt * 7.5 + info_cnt * 1.5
    score = round(max(0.0, 100.0 - penalty), 1)
    if err_cnt > 0:
        status = "critical"
    elif warn_cnt > 0:
        status = "warning"
    else:
        status = "healthy"

    if score >= 92.0 and err_cnt == 0:
        grade = "S"
    elif score >= 82.0 and err_cnt == 0:
        grade = "A"
    elif score >= 70.0:
        grade = "B"
    elif score >= 55.0:
        grade = "C"
    else:
        grade = "D"

    summary = {
        "errors": err_cnt,
        "warnings": warn_cnt,
        "infos": info_cnt,
        "total_issues": len(issues),
        "tampering_count": sum(1 for i in issues if i.category == "tampering"),
        "topology_gap_count": sum(1 for i in issues if i.category == "topology"),
        "degenerate_count": sum(1 for i in issues if i.category == "degeneracy"),
        "duplicate_count": sum(1 for i in issues if i.category == "duplication"),
        "collision_count": sum(1 for i in issues if i.category == "collision"),
    }

    return LegacyAuditReport(
        dxf_path=resolved_str,
        sha256=digest,
        insunits=insunits,
        entity_count=len(entities),
        health_score=score,
        grade=grade,
        status=status,
        summary=summary,
        issues=tuple(issues),
        drawing_structure=drawing_structure,
    )


def audit_drawing(
    dxf_path: Path | str | Any = None,
    *,
    gap_tolerance_mm: float = 2.0,
    dim_rel_tol: float = 0.02,
    dim_abs_tol: float = 0.15,
    dxf_doc: Any | None = None,
) -> LegacyAuditReport:
    """Audit a DXF drawing from path or pre-parsed in-memory `dxf_doc` without redundant `ezdxf.readfile`."""
    return audit_legacy_dxf(
        dxf_path,
        gap_tolerance_mm=gap_tolerance_mm,
        dim_rel_tol=dim_rel_tol,
        dim_abs_tol=dim_abs_tol,
        dxf_doc=dxf_doc,
    )


def clean_legacy_dxf(
    dxf_path: Path | str,
    output_path: Path | str,
    *,
    remove_zero_length: bool = True,
    remove_duplicates: bool = True,
    close_micro_gaps_tol: float = 0.8,
    normalize_insunits: int | None = 4,
) -> dict[str, Any]:
    """Deterministically clean degenerate entities, duplicates & micro-gaps on a copy of a legacy DXF.

    Note: `close_micro_gaps_tol` is specified in physical millimetres (mm) and is automatically
    converted to the drawing's `$INSUNITS` before snapping endpoints.
    """
    src = Path(dxf_path).expanduser().resolve(strict=True)
    out = Path(output_path).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    doc = ezdxf.readfile(src)
    before_report = audit_legacy_dxf(src, gap_tolerance_mm=max(2.0, close_micro_gaps_tol), dxf_doc=doc)
    msp = doc.modelspace()

    removed_degenerate: list[str] = []
    removed_duplicates: list[str] = []
    snapped_gap_handles: list[str] = []

    orig_units = int(getattr(doc, "units", 0) or 0)
    if normalize_insunits is not None and orig_units == 0:
        doc.units = int(normalize_insunits)
    effective_units = int(getattr(doc, "units", 0) or 0)

    degen_tol_doc = _mm_to_doc_units(1e-4, effective_units)
    gap_tol_doc = _mm_to_doc_units(close_micro_gaps_tol, effective_units)
    coord_q = _mm_to_doc_units(1e-3, effective_units)
    text_q = _mm_to_doc_units(1e-2, effective_units)
    snap_q = _mm_to_doc_units(0.002, effective_units)

    # Pass 1: Remove 3D-true zero-length / degenerate entities (preserves vertical Z edges & extruded thickness!)
    if remove_zero_length:
        for ent in list(msp):
            if not ent.is_alive:
                continue
            dt = ent.dxftype()
            eh = str(ent.dxf.handle).upper()
            thick = abs(_entity_thickness(ent))
            drop = False
            if dt == "LINE":
                s, e = ent.dxf.start, ent.dxf.end
                len_3d = hypot(float(e.x) - float(s.x), float(e.y) - float(s.y), float(e.z) - float(s.z))
                drop = len_3d <= degen_tol_doc and thick <= degen_tol_doc
            elif dt in {"CIRCLE", "ARC"}:
                drop = float(ent.dxf.radius) <= degen_tol_doc
            elif dt == "LWPOLYLINE":
                pts = [(float(x), float(y)) for x, y in ent.get_points("xy")]
                path_len = sum(
                    hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]) for i in range(max(0, len(pts) - 1))
                )
                drop = (len(pts) < 2 or path_len <= degen_tol_doc) and thick <= degen_tol_doc
            elif dt in {"TEXT", "MTEXT"}:
                txt_s = str(ent.dxf.get("text", "")).strip() if dt == "TEXT" else ent.plain_text().strip()
                drop = not txt_s
            if drop:
                msp.delete_entity(ent)
                removed_degenerate.append(eh)

    # Pass 2: Deduplicate exact 3D overlapping LINE / CIRCLE / LWPOLYLINE / TEXT (preserves distinct Z heights!)
    if remove_duplicates:
        seen_ln: set[tuple[Any, ...]] = set()
        seen_cir: set[tuple[Any, ...]] = set()
        seen_poly: set[tuple[Any, ...]] = set()
        seen_txt: set[tuple[Any, ...]] = set()
        for ent in list(msp):
            if not ent.is_alive:
                continue
            dt = ent.dxftype()
            eh = str(ent.dxf.handle).upper()
            lyr = str(ent.dxf.get("layer", "0")).upper()
            thick_q = _quantize(_entity_thickness(ent), coord_q)
            ext_k = _extrusion_key(ent)

            if dt == "LINE":
                s, e = ent.dxf.start, ent.dxf.end
                pa = (_quantize(float(s.x), coord_q), _quantize(float(s.y), coord_q), _quantize(float(s.z), coord_q))
                pb = (_quantize(float(e.x), coord_q), _quantize(float(e.y), coord_q), _quantize(float(e.z), coord_q))
                key = (lyr, min(pa, pb), max(pa, pb), thick_q, ext_k)
                if key in seen_ln:
                    msp.delete_entity(ent)
                    removed_duplicates.append(eh)
                else:
                    seen_ln.add(key)
            elif dt == "CIRCLE":
                c = ent.dxf.center
                key_c = (
                    lyr,
                    _quantize(float(c.x), coord_q),
                    _quantize(float(c.y), coord_q),
                    _quantize(float(c.z), coord_q),
                    _quantize(float(ent.dxf.radius), coord_q),
                    thick_q,
                    ext_k,
                )
                if key_c in seen_cir:
                    msp.delete_entity(ent)
                    removed_duplicates.append(eh)
                else:
                    seen_cir.add(key_c)
            elif dt == "LWPOLYLINE":
                elev_q = _quantize(float(ent.dxf.get("elevation", 0.0)), coord_q)
                pts_q = tuple(
                    (_quantize(float(x), coord_q), _quantize(float(y), coord_q), round(float(b), 4))
                    for x, y, _, _, b in ent.get_points("xyseb")
                )
                key_p = (lyr, elev_q, bool(ent.closed), pts_q, thick_q, ext_k)
                if key_p in seen_poly:
                    msp.delete_entity(ent)
                    removed_duplicates.append(eh)
                else:
                    seen_poly.add(key_p)
            elif dt in {"TEXT", "MTEXT"}:
                txt_s = str(ent.dxf.get("text", "")).strip() if dt == "TEXT" else ent.plain_text().strip()
                ins = (ent.get_placement()[1] or ent.dxf.insert) if dt == "TEXT" else ent.dxf.insert
                h_val = float(ent.dxf.get("height" if dt == "TEXT" else "char_height", 3.5))
                rot_val = round(float(ent.dxf.get("rotation", 0.0)), 2)
                key_t = (
                    lyr,
                    _quantize(float(ins.x), text_q),
                    _quantize(float(ins.y), text_q),
                    _quantize(float(ins.z), text_q),
                    _quantize(h_val, coord_q),
                    rot_val,
                    txt_s,
                )
                if key_t in seen_txt:
                    msp.delete_entity(ent)
                    removed_duplicates.append(eh)
                else:
                    seen_txt.add(key_t)

    # Pass 3: Close micro-gaps using $INSUNITS-scaled tolerance & 3D Z-elevation matching
    if close_micro_gaps_tol > 0.0:
        contour_lines: list[Any] = []
        for ent in msp:
            if not ent.is_alive:
                continue
            lyr = str(ent.dxf.get("layer", "0"))
            if _NON_CONTOUR_LAYER_RE.search(lyr):
                continue
            if ent.dxftype() == "LWPOLYLINE" and not ent.closed:
                pts = list(ent.get_points("xyseb"))
                if len(pts) >= 3:
                    x0, y0 = float(pts[0][0]), float(pts[0][1])
                    xl, yl = float(pts[-1][0]), float(pts[-1][1])
                    d_close = hypot(xl - x0, yl - y0)
                    if 0.0 < d_close <= gap_tol_doc:
                        is_redundant_last = False
                        if len(pts) >= 4 and abs(float(pts[-2][4])) < 1e-9 and abs(float(pts[-1][4])) < 1e-9:
                            if d_close <= degen_tol_doc:
                                is_redundant_last = True
                            else:
                                xp, yp = float(pts[-2][0]), float(pts[-2][1])
                                ux, uy = xl - xp, yl - yp
                                gx, gy = x0 - xl, y0 - yl
                                len_u = hypot(ux, uy)
                                if len_u > degen_tol_doc:
                                    cross = abs(ux * gy - uy * gx)
                                    perp_dist = cross / len_u
                                    collinear_tol = _mm_to_doc_units(1e-2, effective_units)
                                    if perp_dist <= collinear_tol and cross <= 0.05 * len_u * d_close:
                                        is_redundant_last = True
                        if is_redundant_last:
                            ent.set_points(pts[:-1], format="xyseb")
                        ent.closed = True
                        snapped_gap_handles.append(str(ent.dxf.handle).upper())
            elif ent.dxftype() == "LINE":
                s, e = ent.dxf.start, ent.dxf.end
                if hypot(float(e.x) - float(s.x), float(e.y) - float(s.y)) > degen_tol_doc:
                    contour_lines.append(ent)

        buckets: dict[tuple[int, int, int], list[tuple[Any, str, float, float, float]]] = {}
        for ln in contour_lines:
            s, e = ln.dxf.start, ln.dxf.end
            for attr, px, py, pz in (
                ("start", float(s.x), float(s.y), float(s.z)),
                ("end", float(e.x), float(e.y), float(e.z)),
            ):
                k = (_quantize(px, snap_q), _quantize(py, snap_q), _quantize(pz, snap_q))
                buckets.setdefault(k, []).append((ln, attr, px, py, pz))
        dangling = [items[0] for items in buckets.values() if len(items) == 1]
        used_idx: set[int] = set()
        if len(dangling) >= 2 and gap_tol_doc > degen_tol_doc:
            c_size_cln = max(gap_tol_doc, 1e-6) * (1.0 + 1e-12)
            gap_sq_cln = gap_tol_doc * gap_tol_doc * (1.0 + 1e-11)
            cln_grid: dict[tuple[int, int, int], list[tuple[int, Any, float, float, float]]] = {}
            cln_cz: set[int] = set()
            cln_cells: list[tuple[int, int, int]] = []
            for idx_d, (ln_d, _, dx_v, dy_v, dz_v) in enumerate(dangling):
                ck_d = (floor(dx_v / c_size_cln), floor(dy_v / c_size_cln), floor(dz_v / c_size_cln))
                cln_cells.append(ck_d)
                cln_cz.add(ck_d[2])
                cln_grid.setdefault(ck_d, []).append((idx_d, ln_d, dx_v, dy_v, dz_v))
            one_z_cln = len(cln_cz) == 1
            for i, (ln_a, attr_a, ax, ay, az) in enumerate(dangling):
                if i in used_idx:
                    continue
                cx_d, cy_d, cz_d = cln_cells[i]
                z_nb = (cz_d,) if one_z_cln else tuple(zn for zn in (cz_d - 1, cz_d, cz_d + 1) if zn in cln_cz)
                match_j = -1
                match_pt: tuple[float, float, float] | None = None
                for dx_c in (-1, 0, 1):
                    for dy_c in (-1, 0, 1):
                        for nz_c in z_nb:
                            b_d = cln_grid.get((cx_d + dx_c, cy_d + dy_c, nz_c))
                            if not b_d:
                                continue
                            for j, ln_b, bx, by, bz in b_d:
                                if j <= i or j in used_idx or ln_a.dxf.handle == ln_b.dxf.handle:
                                    continue
                                if match_j >= 0 and j >= match_j:
                                    continue
                                ddx, ddy, ddz = bx - ax, by - ay, bz - az
                                if ddx * ddx + ddy * ddy + ddz * ddz > gap_sq_cln:
                                    continue
                                dist_3d = hypot(ddx, ddy, ddz)
                                if degen_tol_doc < dist_3d <= gap_tol_doc:
                                    match_j = j
                                    match_pt = (bx, by, bz)
                if match_j >= 0 and match_pt is not None:
                    setattr(ln_a.dxf, attr_a, match_pt)
                    snapped_gap_handles.append(str(ln_a.dxf.handle).upper())
                    used_idx.add(i)
                    used_idx.add(match_j)

    audit_res = doc.audit()
    if audit_res.has_errors:
        raise ValueError(f"cleaned DXF failed ezdxf audit with {len(audit_res.errors)} errors")

    with tempfile.NamedTemporaryFile(
        mode="wb",
        dir=out.parent,
        prefix=f".{out.stem}-",
        suffix=".dxf",
        delete=False,
    ) as tf:
        tmp_out = Path(tf.name)
    try:
        doc.saveas(tmp_out)
        os.replace(tmp_out, out)
    finally:
        tmp_out.unlink(missing_ok=True)

    after_report = audit_legacy_dxf(out, gap_tolerance_mm=max(2.0, close_micro_gaps_tol))
    return {
        "status": "cleaned",
        "source_path": str(src),
        "output_path": str(out),
        "before_sha256": before_report.sha256,
        "after_sha256": after_report.sha256,
        "removed_degenerate_handles": removed_degenerate,
        "removed_duplicate_handles": removed_duplicates,
        "snapped_gap_handles": snapped_gap_handles,
        "before_health_score": before_report.health_score,
        "after_health_score": after_report.health_score,
        "before_grade": before_report.grade,
        "after_grade": after_report.grade,
        "before_summary": before_report.summary,
        "after_summary": after_report.summary,
        "after_audit": after_report.to_dict(),
    }
