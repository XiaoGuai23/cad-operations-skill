"""Reopen-DXF Post-Condition Verifier for Unified CAD Revisions.

Every revision operation emits explicit, typed `PostConditionSpec` assertions.
After the deterministic CAD kernel writes `revised.dxf` to disk, this verifier
reopens both `baseline.dxf` and `revised.dxf` via `read_dxf_private()`, converts
all geometry into physical millimetres (`mm`) via `$INSUNITS`, and checks each
assertion item-by-item.

This catches:
- Partial execution ("two-hole prompt only created the first hole");
- 10x or 25.4x unit-conversion errors ("Ø2 mm drawn as Ø20 mm or Ø2 in");
- Silent no-op mutations where handles were reported modified without reaching target geometry.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from math import atan, cos, hypot, isclose, isfinite, pi, radians, sin
from pathlib import Path
import re
from typing import Annotated, Any, Literal, Union

from ezdxf import bbox
from pydantic import BaseModel, ConfigDict, Field

from cad_skill_core.dxf_safety import read_dxf_private

from .common import RevisionError, compare_untouched, snapshot_modelspace

_INSUNITS_TO_MM: dict[int, float] = {
    1: 25.4,    # inches
    2: 304.8,   # feet
    4: 1.0,     # mm
    5: 10.0,    # cm
    6: 1000.0,  # m
}

_UNIT_TOKEN_TO_MM: dict[str, float] = {
    "mm": 1.0,
    "毫米": 1.0,
    "cm": 10.0,
    "厘米": 10.0,
    "m": 1000.0,
    "米": 1000.0,
    "in": 25.4,
    "inch": 25.4,
    "inches": 25.4,
    "英寸": 25.4,
    "ft": 304.8,
    "feet": 304.8,
    "英尺": 304.8,
}


def _doc_scale_mm(doc_units: int) -> float:
    return _INSUNITS_TO_MM.get(int(doc_units), 1.0)


def _normalize_dimlfac_for_space(raw_lfac: float, *, is_paperspace: bool) -> float:
    """Apply AutoCAD `$DIMLFAC` sign semantics: negative values apply ONLY to PaperSpace viewport dimensions."""
    if not isfinite(raw_lfac) or abs(raw_lfac) <= 1e-6:
        return 1.0
    if raw_lfac < 0.0:
        return abs(raw_lfac) if is_paperspace else 1.0
    return float(raw_lfac)


def resolve_effective_dimlfac(doc: Any, dim_ent: Any | None = None) -> float:
    """Resolve effective linear measurement factor (`dimlfac`) from entity override, dimstyle, or `$DIMLFAC`."""
    is_paperspace = False
    if dim_ent is not None:
        try:
            is_paperspace = int(dim_ent.dxf.get("paperspace", 0) or 0) == 1
        except Exception:
            is_paperspace = False
        try:
            ovr = dim_ent.get_acad_dstyle(dim_ent.get_dim_style())
            if "dimlfac" in ovr and abs(float(ovr["dimlfac"])) > 1e-6:
                return _normalize_dimlfac_for_space(float(ovr["dimlfac"]), is_paperspace=is_paperspace)
        except Exception:
            pass
        if dim_ent.dxf.hasattr("dimlfac") and abs(float(dim_ent.dxf.get("dimlfac", 0.0) or 0.0)) > 1e-6:
            return _normalize_dimlfac_for_space(float(dim_ent.dxf.get("dimlfac")), is_paperspace=is_paperspace)
        ds_name = str(dim_ent.dxf.get("dimstyle", "Standard") or "Standard")
        # Ignore ezdxf's built-in `EZ*` setup styles (`EZDXF` sets dimlfac=100 assuming 1m->100cm even when doc.units=4 mm)
        if hasattr(doc, "dimstyles") and ds_name in doc.dimstyles and not ds_name.upper().startswith("EZ"):
            ds = doc.dimstyles.get(ds_name)
            ds_lfac = float(ds.dxf.get("dimlfac", 0.0) or 0.0)
            if abs(ds_lfac) > 1e-6:
                return _normalize_dimlfac_for_space(ds_lfac, is_paperspace=is_paperspace)
    try:
        hdr_lfac = float(doc.header.get("$DIMLFAC", 1.0) or 1.0)
        has_ezdxf_style = hasattr(doc, "dimstyles") and "EZDXF" in doc.dimstyles
        if abs(hdr_lfac) > 1e-6 and not (has_ezdxf_style and isclose(abs(hdr_lfac), 100.0, rel_tol=1e-4)):
            return _normalize_dimlfac_for_space(hdr_lfac, is_paperspace=is_paperspace)
    except Exception:
        pass
    return 1.0


def resolve_document_dimlfac(doc: Any) -> float:
    """Resolve consistent modelspace nominal/geometry scale factor (`dimlfac`) across active dimensions or `$DIMLFAC`."""
    try:
        dims = [d for d in doc.modelspace().query("DIMENSION") if d.is_alive]
    except Exception:
        dims = []
    factors = [resolve_effective_dimlfac(doc, d) for d in dims]
    non_unit = [f for f in factors if not isclose(f, 1.0, abs_tol=1e-4)]
    if non_unit and len(non_unit) == len(factors):
        first = non_unit[0]
        if all(isclose(f, first, rel_tol=1e-3, abs_tol=1e-3) for f in non_unit):
            return first
    return resolve_effective_dimlfac(doc, None)


def _expected_to_mm(val: float, raw_unit: str | None, doc_units: int, *, doc_dimlfac: float = 1.0) -> float:
    if raw_unit and raw_unit.strip():
        u = raw_unit.strip().lower()
        if u not in _UNIT_TOKEN_TO_MM:
            raise RevisionError(f"unsupported post-condition unit: {raw_unit!r}")
        if int(doc_units) == 0:
            raise RevisionError("drawing has $INSUNITS=0; cannot verify explicit physical unit")
        phys_mm = float(val) * _UNIT_TOKEN_TO_MM[u]
        eff_lfac = max(1e-6, abs(float(doc_dimlfac)))
        doc_mm = _doc_scale_mm(doc_units)
        if doc_units not in (0, 4) and doc_mm > 1.0 and eff_lfac >= doc_mm * (1.0 - 1e-3):
            ratio = eff_lfac / doc_mm
            if isclose(ratio, round(ratio * 4.0) / 4.0, rel_tol=1e-3):
                return (phys_mm / eff_lfac) * doc_mm
        return phys_mm / eff_lfac
    return float(val) * _doc_scale_mm(doc_units)


class _StrictCheckBase(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CircleExistsAtCheck(_StrictCheckBase):
    check: Literal["circle_exists_at"] = "circle_exists_at"
    center: tuple[float, float]
    diameter: float = Field(gt=0.0)
    center_unit: str | None = None
    diameter_unit: str | None = None
    layer: str | None = None
    tolerance_mm: float = 0.05
    label: str = ""


class BoltCircleExistsCheck(_StrictCheckBase):
    check: Literal["bolt_circle_exists"] = "bolt_circle_exists"
    center: tuple[float, float]
    count: int = Field(ge=2, le=64)
    hole_diameter: float = Field(gt=0.0)
    bolt_circle_diameter: float = Field(gt=0.0)
    start_angle_deg: float = 0.0
    hole_unit: str | None = None
    pcd_unit: str | None = None
    center_unit: str | None = None
    tolerance_mm: float = 0.08
    label: str = ""


class HandlesAbsentCheck(_StrictCheckBase):
    check: Literal["handles_absent"] = "handles_absent"
    handles: list[str] = Field(min_length=1)
    label: str = ""


class HandlesTranslatedCheck(_StrictCheckBase):
    check: Literal["handles_translated"] = "handles_translated"
    handles: list[str] = Field(min_length=1)
    dx: float = 0.0
    dy: float = 0.0
    dx_unit: str | None = None
    dy_unit: str | None = None
    tolerance_mm: float = 0.08
    label: str = ""
    baseline_anchors: dict[str, tuple[float, float]] | None = None


class CircleDiameterEqualsCheck(_StrictCheckBase):
    check: Literal["circle_diameter_equals"] = "circle_diameter_equals"
    handles: list[str] = Field(min_length=1)
    diameter: float = Field(gt=0.0)
    diameter_unit: str | None = None
    tolerance_mm: float = 0.05
    label: str = ""


class DimensionMeasurementCheck(_StrictCheckBase):
    check: Literal["dimension_measurement_equals"] = "dimension_measurement_equals"
    handle: str
    measurement: float = Field(gt=0)
    label: str = "重读原生尺寸标注实测值"


class UntouchedEntitiesCheck(_StrictCheckBase):
    check: Literal["untouched_entities"] = "untouched_entities"
    allowed_handles: list[str]
    label: str = "重读核对未选图元"


class LinearSpanEqualsCheck(_StrictCheckBase):
    check: Literal["linear_span_equals"] = "linear_span_equals"
    handles: list[str] = Field(min_length=1)
    length: float = Field(gt=0.0)
    axis: Literal["auto", "horizontal", "vertical"] = "auto"
    length_unit: str | None = None
    tolerance_mm: float = 0.08
    label: str = ""


class CornerFilletExistsCheck(_StrictCheckBase):
    check: Literal["corner_fillet_exists"] = "corner_fillet_exists"
    radius: float = Field(gt=0.0)
    unit: str | None = None
    min_count: int = Field(default=1, ge=1)
    tolerance_mm: float = 0.10
    label: str = ""


class CornerChamferExistsCheck(_StrictCheckBase):
    check: Literal["corner_chamfer_exists"] = "corner_chamfer_exists"
    distance1: float = Field(gt=0.0)
    distance2: float | None = Field(default=None, gt=0.0)
    distance1_unit: str | None = None
    distance2_unit: str | None = None
    min_count: int = Field(default=1, ge=1)
    tolerance_mm: float = 0.12
    label: str = ""


class MirroredHandlesExistCheck(_StrictCheckBase):
    check: Literal["mirrored_handles_exist"] = "mirrored_handles_exist"
    added_handles: list[str] = Field(min_length=1)
    min_count: int = Field(default=1, ge=1)
    label: str = ""


class TextContainsCheck(_StrictCheckBase):
    check: Literal["text_contains"] = "text_contains"
    handles: list[str] = Field(min_length=1)
    expected_substring: str
    label: str = ""


class NoDuplicatePcdDimensionCheck(_StrictCheckBase):
    """Parameter-free check: ensures merged hole+PCD callout never coexists with a leftover standalone PCD dimension."""

    check: Literal["no_duplicate_pcd_dimension"] = "no_duplicate_pcd_dimension"
    tolerance_mm: float = 0.25
    label: str = ""


class PitchCircleGeometryPreservedCheck(_StrictCheckBase):
    """Parameter-free check: ensures bolt-hole pitch circle (`CENTER`) and bolt-hole `CIRCLE` array survive callout edits."""

    check: Literal["pitch_circle_geometry_preserved"] = "pitch_circle_geometry_preserved"
    tolerance_mm: float = 0.15
    label: str = ""


class LeaderSideMatchesCheck(_StrictCheckBase):
    """Portable check: ensures radial/diameter/leader callouts lie on `expected_side` of their view outline centroid."""

    check: Literal["leader_side_matches"] = "leader_side_matches"
    expected_side: Literal["left", "right"]
    handles: list[str] = Field(default_factory=list)
    label: str = ""


class ResizedCircleDimensionsSyncedCheck(_StrictCheckBase):
    """Parameter-free portable check for hole resizing (`resize_circle`):
    Ensures modified circles keep their exact centers, associated per-hole dimensions match
    reopened circle geometry, and unselected circles remain untouched.
    """

    check: Literal["resized_circle_dimensions_synced"] = "resized_circle_dimensions_synced"
    tolerance_mm: float = 0.08
    label: str = ""


class OutsideRegionGeometryPreservedCheck(_StrictCheckBase):
    """Ensures all leaf geometry (including nested block/array cells) outside `region_box` remains intact."""

    check: Literal["outside_region_geometry_preserved"] = "outside_region_geometry_preserved"
    region_box: tuple[float, float, float, float]
    allowed_translate_mm: tuple[float, float] | None = None
    tolerance_mm: float = 0.08
    label: str = "框外几何与嵌套阵列单元保护核验"


class EntityPropertyEqualsCheck(_StrictCheckBase):
    """Ensures reopened entities match expected `layer`, `color`, and/or `linetype` attributes."""

    check: Literal["entity_property_equals"] = "entity_property_equals"
    handles: list[str] = Field(min_length=1)
    layer: str | None = None
    color: int | None = None
    linetype: str | None = None
    label: str = "图元属性(图层/颜色/线型)核验"


PostConditionSpec = Annotated[
    Union[
        CircleExistsAtCheck,
        BoltCircleExistsCheck,
        HandlesAbsentCheck,
        HandlesTranslatedCheck,
        CircleDiameterEqualsCheck,
        DimensionMeasurementCheck,
        UntouchedEntitiesCheck,
        LinearSpanEqualsCheck,
        CornerFilletExistsCheck,
        CornerChamferExistsCheck,
        MirroredHandlesExistCheck,
        TextContainsCheck,
        NoDuplicatePcdDimensionCheck,
        PitchCircleGeometryPreservedCheck,
        LeaderSideMatchesCheck,
        ResizedCircleDimensionsSyncedCheck,
        OutsideRegionGeometryPreservedCheck,
        EntityPropertyEqualsCheck,
    ],
    Field(discriminator="check"),
]


def _circle_wcs_center(ent: Any) -> tuple[float, float]:
    """Return a CIRCLE/ARC center in WCS (x, y), honoring non-default OCS extrusions (e.g. `(0, 0, -1)`)."""
    c = ent.dxf.center
    try:
        ext = ent.dxf.get("extrusion", (0.0, 0.0, 1.0))
        ex, ey, ez = float(ext[0]), float(ext[1]), float(ext[2])
        if abs(ex) <= 1e-6 and abs(ey) <= 1e-6 and ez > 0.0:
            return float(c.x), float(c.y)
        wc = ent.ocs().to_wcs(c)
        return float(wc.x), float(wc.y)
    except Exception:
        return float(c.x), float(c.y)


def _entity_anchor_xy(ent: Any) -> tuple[float, float] | None:
    dt = ent.dxftype()
    if dt in {"CIRCLE", "ARC"}:
        return _circle_wcs_center(ent)
    if dt == "LINE":
        s, e = ent.dxf.start, ent.dxf.end
        return 0.5 * (float(s.x) + float(e.x)), 0.5 * (float(s.y) + float(e.y))
    ext = bbox.extents([ent])
    if ext.has_data:
        return 0.5 * float(ext.extmin.x + ext.extmax.x), 0.5 * float(ext.extmin.y + ext.extmax.y)
    return None


def _polyline_fillet_radii_doc(ent: Any) -> list[float]:
    radii: list[float] = []
    pts = list(ent.get_points("xyseb"))
    n = len(pts)
    if n < 2:
        return radii
    seg_cnt = n if ent.closed else n - 1
    for idx in range(seg_cnt):
        x0, y0, _, _, bulge = pts[idx]
        x1, y1, _, _, _ = pts[(idx + 1) % n]
        if abs(float(bulge)) > 1e-6:
            chord = hypot(float(x1) - float(x0), float(y1) - float(y0))
            theta = 4.0 * atan(abs(float(bulge)))
            s_half = sin(theta / 2.0)
            if chord > 1e-7 and s_half > 1e-7:
                radii.append(chord / (2.0 * s_half))
    return radii


def _polyline_segment_lengths_doc(ent: Any) -> list[float]:
    pts = [(float(x), float(y)) for x, y in ent.get_points("xy")]
    n = len(pts)
    if n < 2:
        return []
    seg_cnt = n if ent.closed else n - 1
    return [hypot(pts[(i + 1) % n][0] - pts[i][0], pts[(i + 1) % n][1] - pts[i][1]) for i in range(seg_cnt)]


def _extract_entity_text(ent: Any) -> str:
    dt = ent.dxftype()
    if dt in {"TEXT", "ATTRIB", "ATTDEF"}:
        return str(ent.dxf.get("text", ""))
    if dt == "MTEXT":
        return ent.plain_text()
    if dt == "INSERT":
        atts = list(getattr(ent, "attribs", []))
        return " | ".join(f"{a.dxf.get('tag', '')}={a.dxf.get('text', '')}" for a in atts)
    if dt == "DIMENSION":
        raw = str(ent.dxf.get("text", ""))
        if raw and raw != "<>":
            return raw
        if ent.dxf.is_supported("actual_measurement") and ent.dxf.hasattr("actual_measurement"):
            return f"{float(ent.dxf.actual_measurement):g}"
        return raw
    return ""


def verify_revision_post_conditions(
    baseline_dxf: Path | str,
    revised_dxf: Path | str,
    checks: Sequence[PostConditionSpec | dict[str, Any]],
) -> dict[str, Any]:
    """Reopen `baseline_dxf` & `revised_dxf` from disk and verify every post-condition item."""
    base_doc = read_dxf_private(Path(baseline_dxf))
    rev_doc = read_dxf_private(Path(revised_dxf))
    doc_units = int(getattr(rev_doc, "units", 0) or 0)
    scale_mm = _doc_scale_mm(doc_units)
    doc_dimlfac = resolve_document_dimlfac(rev_doc)

    base_by_h = {str(e.dxf.handle).upper(): e for e in base_doc.modelspace() if e.is_alive}
    rev_ents = [e for e in rev_doc.modelspace() if e.is_alive]
    rev_by_h = {str(e.dxf.handle).upper(): e for e in rev_ents}

    from pydantic import TypeAdapter

    adapter: TypeAdapter[PostConditionSpec] = TypeAdapter(PostConditionSpec)
    parsed_checks = [
        c if isinstance(c, _StrictCheckBase) else adapter.validate_python(c)
        for c in checks
    ]

    results: list[dict[str, Any]] = []
    all_passed = True

    for idx, item in enumerate(parsed_checks, start=1):
        passed = False
        detail = ""

        if isinstance(item, CircleExistsAtCheck):
            exp_cx = _expected_to_mm(item.center[0], item.center_unit, doc_units, doc_dimlfac=doc_dimlfac)
            exp_cy = _expected_to_mm(item.center[1], item.center_unit, doc_units, doc_dimlfac=doc_dimlfac)
            exp_d = _expected_to_mm(item.diameter, item.diameter_unit, doc_units, doc_dimlfac=doc_dimlfac)
            matched_h = None
            best_err = float("inf")
            for ent in rev_ents:
                if ent.dxftype() != "CIRCLE":
                    continue
                if item.layer and str(ent.dxf.get("layer", "")).upper() != item.layer.upper():
                    continue
                if str(ent.dxf.get("layer", "")).upper() == "CENTER":
                    continue
                wcx, wcy = _circle_wcs_center(ent)
                cx_mm = wcx * scale_mm
                cy_mm = wcy * scale_mm
                d_mm = 2.0 * float(ent.dxf.radius) * scale_mm
                pos_err = hypot(cx_mm - exp_cx, cy_mm - exp_cy)
                dia_err = abs(d_mm - exp_d)
                best_err = min(best_err, max(pos_err, dia_err))
                if pos_err <= item.tolerance_mm and dia_err <= item.tolerance_mm:
                    matched_h = str(ent.dxf.handle).upper()
                    passed = True
                    detail = f"已核实圆孔 #{matched_h}: 圆心=({cx_mm:.3f}, {cy_mm:.3f}), 实测直径={d_mm:.3f} (期望 {exp_d:.3f})"
                    break
            if not passed:
                detail = f"未找到期望圆孔: 期望圆心=({exp_cx:.3f}, {exp_cy:.3f}), 期望直径={exp_d:.3f} (最小残差={best_err:.3f})"

        elif isinstance(item, BoltCircleExistsCheck):
            exp_cx = _expected_to_mm(item.center[0], item.center_unit, doc_units, doc_dimlfac=doc_dimlfac)
            exp_cy = _expected_to_mm(item.center[1], item.center_unit, doc_units, doc_dimlfac=doc_dimlfac)
            exp_hd = _expected_to_mm(item.hole_diameter, item.hole_unit, doc_units, doc_dimlfac=doc_dimlfac)
            exp_pcd = _expected_to_mm(item.bolt_circle_diameter, item.pcd_unit, doc_units, doc_dimlfac=doc_dimlfac)
            r_pcd = exp_pcd / 2.0
            circles_mm = []
            for e in rev_ents:
                if e.dxftype() == "CIRCLE" and str(e.dxf.get("layer", "")).upper() != "CENTER":
                    wcx, wcy = _circle_wcs_center(e)
                    circles_mm.append(
                        (
                            str(e.dxf.handle).upper(),
                            wcx * scale_mm,
                            wcy * scale_mm,
                            2.0 * float(e.dxf.radius) * scale_mm,
                        )
                    )
            found_cnt = 0
            for k in range(item.count):
                ang = radians(item.start_angle_deg + 360.0 * k / item.count)
                tx = exp_cx + r_pcd * cos(ang)
                ty = exp_cy + r_pcd * sin(ang)
                if any(
                    hypot(cx - tx, cy - ty) <= item.tolerance_mm and abs(dm - exp_hd) <= item.tolerance_mm
                    for _, cx, cy, dm in circles_mm
                ):
                    found_cnt += 1
            passed = found_cnt == item.count
            detail = (
                f"已核实均布螺栓孔 {found_cnt}/{item.count} 处 (孔径={exp_hd:.3f}, 节圆={exp_pcd:.3f})"
            )

        elif isinstance(item, HandlesAbsentCheck):
            still_present = [h.upper() for h in item.handles if h.upper() in rev_by_h]
            passed = len(still_present) == 0
            detail = "目标句柄均已从 DXF 移除" if passed else f"以下句柄仍残留于 DXF: {still_present}"

        elif isinstance(item, HandlesTranslatedCheck):
            exp_dx = _expected_to_mm(item.dx, item.dx_unit, doc_units, doc_dimlfac=doc_dimlfac)
            exp_dy = _expected_to_mm(item.dy, item.dy_unit, doc_units, doc_dimlfac=doc_dimlfac)
            bad: list[str] = []
            for h in item.handles:
                hu = h.upper()
                a_ent = rev_by_h.get(hu)
                if a_ent is None:
                    bad.append(f"#{hu}(missing)")
                    continue
                b_ent = base_by_h.get(hu)
                if b_ent is not None:
                    bp = _entity_anchor_xy(b_ent)
                elif item.baseline_anchors and (hu in item.baseline_anchors or h in item.baseline_anchors):
                    bp = item.baseline_anchors.get(hu) or item.baseline_anchors.get(h)
                else:
                    bad.append(f"#{hu}(missing)")
                    continue
                ap = _entity_anchor_xy(a_ent)
                if bp is None or ap is None:
                    continue
                act_dx = (ap[0] - bp[0]) * scale_mm
                act_dy = (ap[1] - bp[1]) * scale_mm
                if hypot(act_dx - exp_dx, act_dy - exp_dy) > item.tolerance_mm:
                    bad.append(f"#{hu}(actual=({act_dx:.3f},{act_dy:.3f}))")
            passed = len(bad) == 0
            detail = f"已核实 {len(item.handles)} 个图元平移 ({exp_dx:+.3f}, {exp_dy:+.3f})" if passed else f"平移偏差超差: {bad}"

        elif isinstance(item, CircleDiameterEqualsCheck):
            exp_d = _expected_to_mm(item.diameter, item.diameter_unit, doc_units, doc_dimlfac=doc_dimlfac)
            mismatches: list[str] = []
            for h in item.handles:
                hu = h.upper()
                ent = rev_by_h.get(hu)
                if ent is None:
                    mismatches.append(f"#{hu}(not_found)")
                    continue
                if ent.dxftype() in {"CIRCLE", "ARC"}:
                    act_d = 2.0 * float(ent.dxf.radius) * scale_mm
                    if abs(act_d - exp_d) > item.tolerance_mm:
                        mismatches.append(f"#{hu}(实测={act_d:.3f} vs 期望={exp_d:.3f})")
                elif ent.dxftype() == "INSERT":
                    def _iter_virt_circles(ins_obj: Any, depth: int = 0, max_depth: int = 256) -> list[Any]:
                        if depth >= max_depth:
                            return []
                        acc: list[Any] = []
                        for ve in ins_obj.virtual_entities():
                            vt = ve.dxftype()
                            if vt in {"CIRCLE", "ARC"} and str(ve.dxf.get("layer", "")).upper() != "CENTER":
                                acc.append(ve)
                            elif vt == "INSERT":
                                acc.extend(_iter_virt_circles(ve, depth + 1, max_depth))
                        return acc

                    virt_diams = [
                        2.0 * float(ve.dxf.radius) * scale_mm
                        for ve in _iter_virt_circles(ent)
                    ]
                    if not virt_diams or not any(abs(vd - exp_d) <= item.tolerance_mm for vd in virt_diams):
                        mismatches.append(f"#{hu}(INSERT_virt_diams={virt_diams} vs 期望={exp_d:.3f})")
                else:
                    mismatches.append(f"#{hu}(unexpected_type={ent.dxftype()})")
            passed = len(mismatches) == 0
            detail = f"已核实 {len(item.handles)} 处圆孔实测直径={exp_d:.3f}" if passed else f"孔径核验不符: {mismatches}"

        elif isinstance(item, DimensionMeasurementCheck):
            ent = rev_by_h.get(item.handle.upper())
            measured = ent.get_measurement() if ent is not None and ent.dxftype() == "DIMENSION" else None
            passed = isinstance(measured, (int, float)) and isclose(
                measured, item.measurement, rel_tol=1e-4, abs_tol=1e-4
            )
            detail = f"标注 #{item.handle} 实测={measured}，期望={item.measurement:g} 图纸单位"

        elif isinstance(item, UntouchedEntitiesCheck):
            snap_b = snapshot_modelspace(base_doc)
            snap_r = snapshot_modelspace(rev_doc)
            upper_allowed = {str(h).upper() for h in item.allowed_handles}
            exact_allowed = {k for k in (set(snap_b) | set(snap_r)) if k.upper() in upper_allowed}
            changed = compare_untouched(snap_b, snap_r, exact_allowed, 1e-4)
            passed = not changed
            detail = f"范围外变更句柄：{changed}" if changed else "未选图元与基准图一致"

        elif isinstance(item, LinearSpanEqualsCheck):
            exp_len = _expected_to_mm(item.length, item.length_unit, doc_units, doc_dimlfac=doc_dimlfac)
            mismatches_l: list[str] = []
            for h in item.handles:
                hu = h.upper()
                ent = rev_by_h.get(hu)
                if ent is None:
                    mismatches_l.append(f"#{hu}(not_found)")
                    continue
                dt = ent.dxftype()
                if dt == "LINE":
                    s, e = ent.dxf.start, ent.dxf.end
                    dx_mm = abs(float(e.x) - float(s.x)) * scale_mm
                    dy_mm = abs(float(e.y) - float(s.y)) * scale_mm
                    if item.axis == "horizontal":
                        act_l = dx_mm
                    elif item.axis == "vertical":
                        act_l = dy_mm
                    else:
                        act_l = hypot(dx_mm, dy_mm)
                    ok_l = abs(act_l - exp_len) <= item.tolerance_mm
                else:
                    ext = bbox.extents([ent])
                    if not ext.has_data:
                        mismatches_l.append(f"#{hu}(empty_bbox)")
                        continue
                    w_mm = float(ext.extmax.x - ext.extmin.x) * scale_mm
                    h_mm = float(ext.extmax.y - ext.extmin.y) * scale_mm
                    if item.axis == "horizontal":
                        act_l = w_mm
                        ok_l = abs(w_mm - exp_len) <= item.tolerance_mm
                    elif item.axis == "vertical":
                        act_l = h_mm
                        ok_l = abs(h_mm - exp_len) <= item.tolerance_mm
                    else:
                        act_l = w_mm if abs(w_mm - exp_len) <= abs(h_mm - exp_len) else h_mm
                        ok_l = abs(act_l - exp_len) <= item.tolerance_mm
                if not ok_l:
                    mismatches_l.append(f"#{hu}(实测={act_l:.3f} vs 期望={exp_len:.3f})")
            passed = len(mismatches_l) == 0
            detail = f"已核实线性跨度={exp_len:.3f}" if passed else f"线性跨度核验不符: {mismatches_l}"

        elif isinstance(item, CornerFilletExistsCheck):
            exp_r = _expected_to_mm(item.radius, item.unit, doc_units, doc_dimlfac=doc_dimlfac)
            hit_r = 0
            for ent in rev_ents:
                if ent.dxftype() == "ARC":
                    if abs(float(ent.dxf.radius) * scale_mm - exp_r) <= item.tolerance_mm:
                        hit_r += 1
                elif ent.dxftype() == "LWPOLYLINE":
                    for r_doc in _polyline_fillet_radii_doc(ent):
                        if abs(r_doc * scale_mm - exp_r) <= item.tolerance_mm:
                            hit_r += 1
            passed = hit_r >= item.min_count
            detail = f"已核实 R={exp_r:.3f} 圆角特征 {hit_r} 处 (至少需 {item.min_count} 处)"

        elif isinstance(item, CornerChamferExistsCheck):
            d1_mm = _expected_to_mm(item.distance1, item.distance1_unit, doc_units, doc_dimlfac=doc_dimlfac)
            d2_mm = (
                _expected_to_mm(item.distance2, item.distance2_unit, doc_units, doc_dimlfac=doc_dimlfac)
                if item.distance2 is not None
                else d1_mm
            )
            exp_chord = hypot(d1_mm, d2_mm)
            hit_c = 0
            for ent in rev_ents:
                if ent.dxftype() == "LINE":
                    s, e = ent.dxf.start, ent.dxf.end
                    seg_mm = hypot(float(e.x) - float(s.x), float(e.y) - float(s.y)) * scale_mm
                    if abs(seg_mm - exp_chord) <= item.tolerance_mm:
                        hit_c += 1
                elif ent.dxftype() == "LWPOLYLINE":
                    for seg_doc in _polyline_segment_lengths_doc(ent):
                        if abs(seg_doc * scale_mm - exp_chord) <= item.tolerance_mm:
                            hit_c += 1
            passed = hit_c >= item.min_count
            detail = f"已核实倒角斜边长={exp_chord:.3f} 特征 {hit_c} 处 (至少需 {item.min_count} 处)"

        elif isinstance(item, MirroredHandlesExistCheck):
            present_cnt = sum(1 for h in item.added_handles if h.upper() in rev_by_h)
            passed = present_cnt >= item.min_count and present_cnt == len(item.added_handles)
            detail = f"已核实镜像生成图元 {present_cnt}/{len(item.added_handles)} 个"

        elif isinstance(item, TextContainsCheck):
            bad_t: list[str] = []
            for h in item.handles:
                hu = h.upper()
                ent = rev_by_h.get(hu)
                if ent is None:
                    bad_t.append(f"#{hu}(not_found)")
                    continue
                actual_txt = _extract_entity_text(ent)
                if item.expected_substring not in actual_txt and not isclose(
                    _try_float(actual_txt), _try_float(item.expected_substring), abs_tol=1e-3
                ):
                    bad_t.append(f"#{hu}(actual={actual_txt!r})")
            passed = len(bad_t) == 0
            detail = f"已核实文字包含「{item.expected_substring}」" if passed else f"文字核验不符: {bad_t}"

        elif isinstance(item, NoDuplicatePcdDimensionCheck):
            passed, detail = _verify_no_duplicate_pcd_dimension(rev_ents, scale_mm, item.tolerance_mm)

        elif isinstance(item, PitchCircleGeometryPreservedCheck):
            base_units = int(getattr(base_doc, "units", 0) or 0)
            base_scale_mm = _doc_scale_mm(base_units)
            base_ents = [e for e in base_doc.modelspace() if e.is_alive]
            passed, detail = _verify_pitch_circle_preserved(
                base_ents, base_scale_mm, rev_ents, scale_mm, item.tolerance_mm
            )

        elif isinstance(item, LeaderSideMatchesCheck):
            passed, detail = _verify_leader_side_matches(
                rev_ents, rev_by_h, item.expected_side, item.handles
            )

        elif isinstance(item, ResizedCircleDimensionsSyncedCheck):
            base_units = int(getattr(base_doc, "units", 0) or 0)
            base_scale_mm = _doc_scale_mm(base_units)
            base_ents = [e for e in base_doc.modelspace() if e.is_alive]
            passed, detail = _verify_resized_circle_dimensions_synced(
                base_ents, base_scale_mm, rev_ents, scale_mm, item.tolerance_mm, rev_doc=rev_doc
            )

        elif isinstance(item, OutsideRegionGeometryPreservedCheck):
            passed, detail, _ = verify_outside_region_geometry_preserved(
                base_doc,
                rev_doc,
                item.region_box,
                tolerance_mm=item.tolerance_mm,
                allowed_translate_mm=item.allowed_translate_mm,
            )

        elif isinstance(item, EntityPropertyEqualsCheck):
            prop_mismatches: list[str] = []
            for h in item.handles:
                hu = h.upper()
                ent = rev_by_h.get(hu)
                if ent is None:
                    prop_mismatches.append(f"#{hu}(not_found)")
                    continue
                if item.layer is not None:
                    act_lyr = str(ent.dxf.get("layer", "0") or "0")
                    if act_lyr.upper() != item.layer.upper():
                        prop_mismatches.append(f"#{hu}(layer={act_lyr!r}!={item.layer!r})")
                if item.color is not None:
                    act_col = int(ent.dxf.get("color", 256))
                    if act_col != int(item.color):
                        prop_mismatches.append(f"#{hu}(color={act_col}!={int(item.color)})")
                if item.linetype is not None:
                    act_lt = str(ent.dxf.get("linetype", "BYLAYER") or "BYLAYER")
                    if act_lt.upper() != item.linetype.upper():
                        prop_mismatches.append(f"#{hu}(linetype={act_lt!r}!={item.linetype!r})")
            passed = len(prop_mismatches) == 0
            detail = (
                f"已核实 {len(item.handles)} 个图元的图层/颜色/线型属性"
                if passed
                else f"图元属性核验不符: {prop_mismatches}"
            )

        if not passed:
            all_passed = False
        results.append(
            {
                "index": idx,
                "check": item.check,
                "label": item.label or item.check,
                "passed": passed,
                "detail": detail,
            }
        )

    return {
        "passed": all_passed,
        "checked_count": len(results),
        "failed_count": sum(1 for r in results if not r["passed"]),
        "items": results,
    }


def _try_float(s: str) -> float:
    try:
        return float(s.strip())
    except Exception:
        return float("nan")


_COMBINED_HOLE_PCD_RE = re.compile(
    r"(?P<cnt>\d+)\s*[×xX*-]\s*[⌀∅ØøΦφ]?\s*(?P<hd>\d+(?:\.\d+)?)"
    r"[^|\n]{0,20}?(?:均布于?|PCD|BCD|节圆)\s*[:：=]?\s*[⌀∅ØøΦφ]?\s*(?P<pcd>\d+(?:\.\d+)?)",
    re.IGNORECASE,
)


def detect_bolt_circle_summary_mm(ents: Sequence[Any], scale_mm: float = 1.0) -> dict[str, Any] | None:
    """Detect concentric equal-diameter bolt-hole CIRCLE array and its CENTER pitch circle in physical mm."""
    hole_groups: dict[float, list[tuple[str, float, float, float]]] = {}
    center_circles: list[tuple[str, float, float, float]] = []

    for ent in ents:
        if ent.dxftype() != "CIRCLE":
            continue
        lyr = str(ent.dxf.get("layer", "")).upper()
        h = str(ent.dxf.handle).upper()
        wcx, wcy = _circle_wcs_center(ent)
        cx = wcx * scale_mm
        cy = wcy * scale_mm
        d_mm = 2.0 * float(ent.dxf.radius) * scale_mm
        if lyr == "CENTER":
            center_circles.append((h, cx, cy, d_mm))
        elif lyr not in {"FRAME", "DIM", "HATCH", "TEXT"}:
            key = round(d_mm, 2)
            hole_groups.setdefault(key, []).append((h, cx, cy, d_mm))

    best: dict[str, Any] | None = None
    for _, items in sorted(hole_groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        if len(items) < 2:
            continue
        avg_x = sum(x for _, x, _, _ in items) / len(items)
        avg_y = sum(y for _, _, y, _ in items) / len(items)
        radii_to_ctr = [hypot(x - avg_x, y - avg_y) for _, x, y, _ in items]
        mean_r = sum(radii_to_ctr) / len(radii_to_ctr)
        if mean_r <= 0.5:
            continue
        if max(abs(r - mean_r) for r in radii_to_ctr) > max(0.35, mean_r * 0.02):
            continue
        pcd_mm = 2.0 * mean_r
        hole_d_mm = sum(dm for _, _, _, dm in items) / len(items)
        matched_pc = [
            h
            for h, pcx, pcy, pcd_cand in center_circles
            if hypot(pcx - avg_x, pcy - avg_y) <= max(0.4, mean_r * 0.02)
            and abs(pcd_cand - pcd_mm) <= max(0.4, pcd_mm * 0.02)
        ]
        best = {
            "count": len(items),
            "hole_diameter_mm": round(hole_d_mm, 4),
            "pcd_mm": round(pcd_mm, 4),
            "center_mm": (round(avg_x, 4), round(avg_y, 4)),
            "hole_handles": [h for h, _, _, _ in items],
            "pitch_circle_handles": matched_pc,
        }
        break
    return best


def _extract_standalone_dim_nominal(ent: Any, scale_mm: float) -> float | None:
    txt = str(ent.dxf.get("text", "")).strip()
    if txt and txt != "<>":
        if "×" in txt or "均布" in txt:
            return None
        base = re.split(r"±|\(", txt, maxsplit=1)[0].strip()
        m = re.search(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)(?![0-9.])", base)
        if m:
            try:
                return float(m.group(1))
            except ValueError:
                pass
    try:
        meas = float(ent.get_measurement()) * scale_mm
        if meas > 0:
            return meas
    except Exception:
        pass
    return None


def _dim_spans_pitch_geometry(ent: Any, pcd_mm: float, scale_mm: float, tol_mm: float) -> bool:
    dtype = int(ent.dxf.get("dimtype", 0)) & 7
    eff_tol = max(tol_mm, pcd_mm * 0.02)
    if dtype == 3 and ent.dxf.hasattr("defpoint") and ent.dxf.hasattr("defpoint4"):
        p1, p4 = ent.dxf.defpoint, ent.dxf.defpoint4
        span = hypot(float(p4.x - p1.x), float(p4.y - p1.y)) * scale_mm
        if abs(span - pcd_mm) <= eff_tol:
            return True
    if dtype == 4 and ent.dxf.hasattr("defpoint") and ent.dxf.hasattr("defpoint4"):
        p1, p4 = ent.dxf.defpoint, ent.dxf.defpoint4
        rad = hypot(float(p4.x - p1.x), float(p4.y - p1.y)) * scale_mm
        if abs(2.0 * rad - pcd_mm) <= eff_tol:
            return True
    if ent.dxf.hasattr("defpoint2") and ent.dxf.hasattr("defpoint3"):
        p2, p3 = ent.dxf.defpoint2, ent.dxf.defpoint3
        span = hypot(float(p3.x - p2.x), float(p3.y - p2.y)) * scale_mm
        if abs(span - pcd_mm) <= eff_tol:
            return True
    return False


def _verify_no_duplicate_pcd_dimension(
    rev_ents: Sequence[Any], scale_mm: float, tol_mm: float
) -> tuple[bool, str]:
    bolt = detect_bolt_circle_summary_mm(rev_ents, scale_mm)
    combined_hits: list[tuple[str, str, int, float, float]] = []

    for ent in rev_ents:
        if ent.dxftype() not in {"DIMENSION", "TEXT", "MTEXT"}:
            continue
        txt = _extract_entity_text(ent).strip()
        if not txt:
            continue
        m = _COMBINED_HOLE_PCD_RE.search(txt)
        if m:
            combined_hits.append(
                (
                    str(ent.dxf.handle).upper(),
                    txt,
                    int(m.group("cnt")),
                    float(m.group("hd")),
                    float(m.group("pcd")),
                )
            )

    if len(combined_hits) > 1:
        hs = [f"#{h}({t})" for h, t, _, _, _ in combined_hits]
        return False, f"检测到多条重复的合并孔组标注: {hs}"

    outline_circle_diams = {
        round(2.0 * float(e.dxf.radius) * scale_mm, 2)
        for e in rev_ents
        if e.dxftype() == "CIRCLE" and str(e.dxf.get("layer", "")).upper() not in {"CENTER", "FRAME", "DIM"}
    }

    if combined_hits:
        comb_h, comb_txt, comb_cnt, comb_hd, comb_pcd = combined_hits[0]
        if bolt is not None:
            if comb_cnt != bolt["count"]:
                return (
                    False,
                    f"合并标注孔数 ({comb_cnt}) 与实测圆孔数 ({bolt['count']}) 不一致: 「{comb_txt}」",
                )
            view_scale = bolt["pcd_mm"] / comb_pcd if comb_pcd > 1e-6 else 1.0
            if abs(comb_hd * view_scale - bolt["hole_diameter_mm"]) > max(tol_mm, 0.15):
                return (
                    False,
                    f"合并标注孔径/节圆比例与实测几何不符: 标注「{comb_txt}」, 实测孔径={bolt['hole_diameter_mm']:.2f}, 实测节圆={bolt['pcd_mm']:.2f}",
                )

        duplicate_dims: list[str] = []
        geom_pcd = bolt["pcd_mm"] if bolt is not None else comb_pcd
        for ent in rev_ents:
            eh = str(ent.dxf.handle).upper()
            if eh == comb_h or ent.dxftype() != "DIMENSION":
                continue
            nom = _extract_standalone_dim_nominal(ent, scale_mm)
            spans_pcd = _dim_spans_pitch_geometry(ent, geom_pcd, scale_mm, tol_mm)
            nom_matches_pcd = (
                nom is not None
                and abs(nom - comb_pcd) <= tol_mm
                and not any(abs(nom - od) <= tol_mm for od in outline_circle_diams)
            )
            if spans_pcd or nom_matches_pcd:
                duplicate_dims.append(f"#{eh}({_extract_entity_text(ent)!r})")
        if duplicate_dims:
            return (
                False,
                f"合并孔组标注「{comb_txt}」后仍残留独立节圆尺寸标注: {duplicate_dims}",
            )
        return True, f"已核实合并孔组标注「{comb_txt}」唯一且无残留重复节圆尺寸"

    # Separate style: check there are not >=2 standalone PCD dimensions on the same pitch circle
    if bolt is not None:
        pcd_dims = [
            f"#{str(e.dxf.handle).upper()}({_extract_entity_text(e)!r})"
            for e in rev_ents
            if e.dxftype() == "DIMENSION"
            and _dim_spans_pitch_geometry(e, bolt["pcd_mm"], scale_mm, tol_mm)
            and "×" not in _extract_entity_text(e)
        ]
        if len(pcd_dims) > 1:
            return False, f"检测到重复的独立节圆尺寸标注: {pcd_dims}"
    return True, "已核实图面无重复节圆尺寸标注"


def _verify_pitch_circle_preserved(
    base_ents: Sequence[Any],
    base_scale_mm: float,
    rev_ents: Sequence[Any],
    rev_scale_mm: float,
    tol_mm: float,
) -> tuple[bool, str]:
    base_center_circles = [
        (wcx * base_scale_mm, wcy * base_scale_mm, 2.0 * float(e.dxf.radius) * base_scale_mm)
        for e in base_ents
        if e.dxftype() == "CIRCLE" and str(e.dxf.get("layer", "")).upper() == "CENTER"
        for wcx, wcy in (_circle_wcs_center(e),)
    ]
    rev_center_circles = [
        (wcx * rev_scale_mm, wcy * rev_scale_mm, 2.0 * float(e.dxf.radius) * rev_scale_mm)
        for e in rev_ents
        if e.dxftype() == "CIRCLE" and str(e.dxf.get("layer", "")).upper() == "CENTER"
        for wcx, wcy in (_circle_wcs_center(e),)
    ]
    missing_pcs: list[str] = []
    for bcx, bcy, b_pcd in base_center_circles:
        if not any(
            hypot(rcx - bcx, rcy - bcy) <= tol_mm and abs(r_pcd - b_pcd) <= tol_mm
            for rcx, rcy, r_pcd in rev_center_circles
        ):
            missing_pcs.append(f"center=({bcx:.2f},{bcy:.2f}) ⌀{b_pcd:.2f}")
    if missing_pcs:
        return False, f"节圆 CENTER 几何圆丢失或被篡改: {missing_pcs}"

    base_bolt = detect_bolt_circle_summary_mm(base_ents, base_scale_mm)
    rev_bolt = detect_bolt_circle_summary_mm(rev_ents, rev_scale_mm)
    if base_bolt is not None:
        if rev_bolt is None:
            return False, "改图后未检测到原有均布螺栓孔组几何"
        if (
            rev_bolt["count"] != base_bolt["count"]
            or abs(rev_bolt["hole_diameter_mm"] - base_bolt["hole_diameter_mm"]) > tol_mm
            or abs(rev_bolt["pcd_mm"] - base_bolt["pcd_mm"]) > tol_mm
        ):
            return (
                False,
                f"螺栓孔组几何发生意外变动: 原 {base_bolt['count']}×⌀{base_bolt['hole_diameter_mm']:.2f}@⌀{base_bolt['pcd_mm']:.2f}, "
                f"现 {rev_bolt['count']}×⌀{rev_bolt['hole_diameter_mm']:.2f}@⌀{rev_bolt['pcd_mm']:.2f}",
            )
    if not base_center_circles and base_bolt is None:
        return False, "基准图中不存在节圆或孔组几何可供核对"
    return True, f"已核实节圆 CENTER 几何圆 ({len(base_center_circles)} 处) 与孔组几何完整保留"


def _cluster_outline_x_centers(ents: Sequence[Any], merge_gap: float = 12.0) -> list[float]:
    spans: list[tuple[float, float]] = []
    for ent in ents:
        if str(ent.dxf.get("layer", "")).upper() not in {"OUTLINE", "STRUCT", "VISIBLE", "0"}:
            continue
        if ent.dxftype() not in {"LINE", "CIRCLE", "ARC", "LWPOLYLINE"}:
            continue
        try:
            eb = bbox.extents([ent])
        except Exception:
            continue
        if eb.has_data:
            spans.append((float(eb.extmin.x), float(eb.extmax.x)))
    if not spans:
        return []
    spans.sort(key=lambda item: item[0])
    merged: list[list[float]] = [[spans[0][0], spans[0][1]]]
    for x0, x1 in spans[1:]:
        if x0 <= merged[-1][1] + merge_gap:
            merged[-1][1] = max(merged[-1][1], x1)
        else:
            merged.append([x0, x1])
    return [0.5 * (m[0] + m[1]) for m in merged]


def _verify_leader_side_matches(
    rev_ents: Sequence[Any],
    rev_by_h: dict[str, Any],
    expected_side: Literal["left", "right"],
    handles: Sequence[str],
) -> tuple[bool, str]:
    cxs = _cluster_outline_x_centers(rev_ents)
    if not cxs:
        return False, "未找到用于判定引线左右侧的轮廓几何中心"

    candidates = (
        [rev_by_h[h.upper()] for h in handles if h.upper() in rev_by_h]
        if handles
        else [
            e
            for e in rev_ents
            if e.dxftype() == "LEADER"
            or (e.dxftype() == "DIMENSION" and (int(e.dxf.get("dimtype", 0)) & 7) in {3, 4})
        ]
    )
    if not candidates:
        return False, "未找到需要核验侧向的引线或径向/直径标注图元"

    votes: list[tuple[str, str, float, float]] = []
    for ent in candidates:
        eh = str(ent.dxf.handle).upper()
        dt = ent.dxftype()
        if dt == "DIMENSION" and ent.dxf.hasattr("text_midpoint"):
            lx = float(ent.dxf.text_midpoint.x)
            dtype = int(ent.dxf.get("dimtype", 0)) & 7
            anchor_x = lx
            if dtype == 3 and ent.dxf.hasattr("defpoint") and ent.dxf.hasattr("defpoint4"):
                anchor_x = 0.5 * (float(ent.dxf.defpoint.x) + float(ent.dxf.defpoint4.x))
            elif dtype == 4 and ent.dxf.hasattr("defpoint"):
                anchor_x = float(ent.dxf.defpoint.x)
            rcx = min(cxs, key=lambda c: abs(anchor_x - c))
            if not handles and abs(lx - rcx) <= 1.5:
                continue
            side = "right" if lx >= rcx else "left"
            votes.append((eh, side, lx, rcx))
        elif dt == "LEADER":
            verts = list(ent.vertices)
            if verts:
                sx, ex = float(verts[0][0]), float(verts[-1][0])
                rcx = min(cxs, key=lambda c: abs(sx - c))
                side = "right" if ex >= rcx else "left"
                votes.append((eh, side, ex, rcx))

    if not votes:
        return False, "目标图元不包含可测量的引线坐标"

    if handles:
        wrong = [f"#{eh}(actual={s}, x={lx:.1f}, cx={rcx:.1f})" for eh, s, lx, rcx in votes if s != expected_side]
        if wrong:
            return False, f"引线侧向未全部满足 {expected_side}: {wrong}"
        return True, f"已核实 {len(votes)} 处引线/径向标注均位于视图轮廓 {expected_side} 侧"

    hit_cnt = sum(1 for _, s, _, _ in votes if s == expected_side)
    other_cnt = len(votes) - hit_cnt
    if hit_cnt > other_cnt:
        return True, f"已核实引线侧向为 {expected_side} ({hit_cnt}/{len(votes)})"
    return False, f"引线侧向不符: 期望 {expected_side}, 实测 {expected_side}={hit_cnt}/{len(votes)}"


_GROUP_DIAM_CALLOUT_RE = re.compile(
    r"^\s*(?P<cnt>\d+)\s*[×xX*-]\s*(?P<sym>(?:%%[cC]|[⌀∅ØøΦφФфRr])\s*)?(?P<val>\d+(?:\.\d+)?)"
)


def _point_in_poly_2d(px: float, py: float, poly: Sequence[tuple[float, float]]) -> bool:
    """Even-odd ray casting point-in-polygon check."""
    inside = False
    n = len(poly)
    if n < 3:
        return False
    j = n - 1
    for i in range(n):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if ((yi > py) != (yj > py)) and (px < (xj - xi) * (py - yi) / ((yj - yi) or 1e-12) + xi):
            inside = not inside
        j = i
    return inside


def _extract_part_contours_2d(doc: Any) -> list[tuple[str, list[tuple[float, float]], tuple[float, float, float, float]]]:
    """Extract outer part contours (closed LWPOLYLINEs and flange outer rim CIRCLEs) for multi-part attribution."""
    skip_layers = {"CENTER", "FRAME", "BORDER", "TITLE", "DIM", "HATCH", "TEXT"}
    polys: list[tuple[str, list[tuple[float, float]], tuple[float, float, float, float]]] = []
    circles_raw: list[tuple[str, float, float, float]] = []
    for ent in doc.modelspace():
        if not ent.is_alive:
            continue
        lyr = str(ent.dxf.get("layer", "") or "").upper()
        if lyr in skip_layers:
            continue
        eh = str(ent.dxf.handle).upper()
        dt = ent.dxftype()
        if dt == "LWPOLYLINE":
            pts = [(float(x), float(y)) for x, y in ent.get_points("xy")]
            is_cl = bool(ent.closed) or (len(pts) >= 3 and hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) <= 1e-3)
            if is_cl and len(pts) >= 3:
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                if max(xs) - min(xs) > 1e-3 and max(ys) - min(ys) > 1e-3:
                    polys.append((eh, pts, (min(xs), min(ys), max(xs), max(ys))))
        elif dt == "CIRCLE":
            cx, cy = _circle_wcs_center(ent)
            circles_raw.append((eh, cx, cy, float(ent.dxf.radius)))

    # Add outer flange rim circles that enclose at least 2 smaller non-concentric holes
    for eh, cx, cy, r in circles_raw:
        enclosed_smaller = sum(
            1
            for o_eh, ocx, ocy, orad in circles_raw
            if o_eh != eh
            and orad < r * 0.48
            and hypot(ocx - cx, ocy - cy) > orad * 0.5
            and hypot(ocx - cx, ocy - cy) + orad < r * 0.995
        )
        if enclosed_smaller >= 2:
            ring_pts = [
                (cx + r * cos(2.0 * pi * k / 32.0), cy + r * sin(2.0 * pi * k / 32.0))
                for k in range(32)
            ]
            polys.append((eh, ring_pts, (cx - r, cy - r, cx + r, cy + r)))
    return polys


def _collect_circles_with_virtual_mm(
    ents: Sequence[Any],
    scale_mm: float,
    skip_layers: set[str],
) -> tuple[dict[str, tuple[float, float, float]], list[tuple[str, float, float, float]]]:
    """Return `(direct_by_handle, all_including_virtual)` of `(key, cx_mm, cy_mm, r_mm)`."""
    direct: dict[str, tuple[float, float, float]] = {}
    all_c: list[tuple[str, float, float, float]] = []
    v_idx = 0
    for ent in ents:
        dt = ent.dxftype()
        if dt == "CIRCLE" and str(ent.dxf.get("layer", "")).upper() not in skip_layers:
            wcx, wcy = _circle_wcs_center(ent)
            h = str(ent.dxf.handle).upper()
            item = (wcx * scale_mm, wcy * scale_mm, float(ent.dxf.radius) * scale_mm)
            direct[h] = item
            all_c.append((h, item[0], item[1], item[2]))
        elif dt == "INSERT":
            leaves: list[tuple[tuple[Any, ...], tuple[float, float, float, float]]] = []
            if _expand_leaf_primitives_with_boxes(ent, scale_mm, leaves):
                for sig, _ in leaves:
                    if sig[0] == "CIRCLE" and str(sig[1]).upper() not in skip_layers:
                        v_idx += 1
                        all_c.append((f"{str(ent.dxf.handle).upper()}#{v_idx}", float(sig[2]), float(sig[3]), float(sig[4])))
    return direct, all_c


def _verify_resized_circle_dimensions_synced(
    base_ents: Sequence[Any],
    base_scale_mm: float,
    rev_ents: Sequence[Any],
    rev_scale_mm: float,
    tol_mm: float = 0.08,
    *,
    rev_doc: Any | None = None,
) -> tuple[bool, str]:
    """Verify reopened circle centers, changed circle diameters vs associated dimensions, group counts, and untouched holes."""
    skip_layers = {"CENTER", "FRAME", "BORDER", "TITLE", "DIM", "HATCH", "TEXT"}
    base_circles, base_all_circles = _collect_circles_with_virtual_mm(base_ents, base_scale_mm, skip_layers)
    rev_circles, rev_all_circles = _collect_circles_with_virtual_mm(rev_ents, rev_scale_mm, skip_layers)

    changed_handles: list[str] = []
    center_drift: list[str] = []
    for h, (bx, by, br) in base_circles.items():
        if h not in rev_circles:
            continue
        rx, ry, rr = rev_circles[h]
        if hypot(rx - bx, ry - by) > tol_mm:
            center_drift.append(f"#{h}(drift={hypot(rx - bx, ry - by):.3f}mm)")
        if abs(rr - br) > tol_mm * 0.5:
            changed_handles.append(h)

    if not changed_handles:
        # Also detect circles resized via single-instance INSERT explosion (new CIRCLE handle at baseline virtual center)
        for rk, rx, ry, rr in rev_all_circles:
            for _, bx, by, br in base_all_circles:
                if hypot(rx - bx, ry - by) <= max(tol_mm, 0.15) and abs(rr - br) > tol_mm * 0.5:
                    changed_handles.append(rk)
                    break

    if center_drift:
        return False, f"扩孔/改孔后检测到孔心偏移: {center_drift}"
    if not changed_handles:
        return False, "未检测到任何发生直径变化的圆孔图元"

    base_dims_by_handle: dict[str, Any] = {
        str(ent.dxf.handle).upper(): ent
        for ent in base_ents
        if ent.dxftype() == "DIMENSION"
    }

    part_polys_rev = _extract_part_contours_2d(rev_doc) if rev_doc is not None else []

    def _count_matching_circles_mm(exp_r_mm: float, anchor_doc_xy: tuple[float, float] | None) -> int:
        r_tol_m = max(tol_mm * 2.0, exp_r_mm * 0.02, 0.15)
        if anchor_doc_xy is not None and part_polys_rev:
            ax, ay = anchor_doc_xy
            for _, poly, (px0, py0, px1, py1) in part_polys_rev:
                pad_p = max(30.0, (2.0 * exp_r_mm / max(rev_scale_mm, 1e-6)) * 4.0)
                if _point_in_poly_2d(ax, ay, poly) or (px0 - pad_p <= ax <= px1 + pad_p and py0 - pad_p <= ay <= py1 + pad_p):
                    local_matches = [
                        1
                        for _, cx_m, cy_m, cr_m in rev_all_circles
                        if abs(cr_m - exp_r_mm) <= r_tol_m
                        and _point_in_poly_2d(cx_m / max(rev_scale_mm, 1e-6), cy_m / max(rev_scale_mm, 1e-6), poly)
                    ]
                    if local_matches or any(
                        _point_in_poly_2d(cx_m / max(rev_scale_mm, 1e-6), cy_m / max(rev_scale_mm, 1e-6), poly)
                        for _, cx_m, cy_m, _ in rev_all_circles
                    ):
                        return len(local_matches)
        return sum(1 for _, _, _, cr_m in rev_all_circles if abs(cr_m - exp_r_mm) <= r_tol_m)

    dim_mismatches: list[str] = []
    checked_dims = 0
    doc_lfac_rev = resolve_document_dimlfac(rev_doc) if rev_doc is not None else 1.0

    for ent in rev_ents:
        dt = ent.dxftype()
        eh = str(ent.dxf.handle).upper()

        # Check standalone / leader group callouts (`N×⌀D`) on MULTILEADER / TEXT / MTEXT
        if dt in {"MULTILEADER", "TEXT", "MTEXT"}:
            if dt == "TEXT":
                g_txt = str(ent.dxf.get("text", "") or "").strip()
            elif dt == "MTEXT":
                g_txt = ent.plain_text().strip()
            else:
                try:
                    g_txt = re.sub(r"\\[A-Za-z][^;]*;|[{}]", "", str(ent.context.mtext.default_content or "")).strip()
                except Exception:
                    g_txt = ""
            m_g = _GROUP_DIAM_CALLOUT_RE.match(g_txt)
            if m_g and (m_g.group("sym") or "").strip():
                claimed_n = int(m_g.group("cnt"))
                sym_s = (m_g.group("sym") or "").strip()
                is_rad_g = sym_s.upper().startswith("R")
                val_g = float(m_g.group("val"))
                exp_r_g = ((val_g / doc_lfac_rev) if is_rad_g else (val_g / (2.0 * doc_lfac_rev))) * rev_scale_mm
                anc_xy = _entity_anchor_xy(ent)
                actual_n = _count_matching_circles_mm(exp_r_g, anc_xy)
                checked_dims += 1
                if actual_n != claimed_n:
                    dim_mismatches.append(
                        f"{dt}#{eh}(group_text={g_txt!r} claims N={claimed_n}, surviving_circles={actual_n})"
                    )
            continue

        if dt != "DIMENSION":
            continue

        dtype = int(ent.dxf.get("dimtype", 0)) & 7
        raw_txt = str(ent.dxf.get("text", "")).strip()
        dim_lfac = resolve_effective_dimlfac(rev_doc, ent) if rev_doc is not None else 1.0
        m_grp_dim = _GROUP_DIAM_CALLOUT_RE.match(raw_txt)
        if m_grp_dim:
            sym_d = (m_grp_dim.group("sym") or "").strip()
            has_diam_or_rad_marker = bool(sym_d) or (dtype in {3, 4})
            if has_diam_or_rad_marker and rev_all_circles:
                claimed_n_d = int(m_grp_dim.group("cnt"))
                is_rad_d = (dtype == 4) or sym_d.upper().startswith("R")
                val_d = float(m_grp_dim.group("val"))
                exp_r_d = ((val_d / dim_lfac) if is_rad_d else (val_d / (2.0 * dim_lfac))) * rev_scale_mm
                anc_dim = _entity_anchor_xy(ent)
                actual_n_d = _count_matching_circles_mm(exp_r_d, anc_dim)
                checked_dims += 1
                if actual_n_d != claimed_n_d:
                    dim_mismatches.append(
                        f"DIM#{eh}(group_text={raw_txt!r} claims N={claimed_n_d}, surviving_circles={actual_n_d})"
                    )
                    continue

        cands: list[tuple[str, float, float, float, float]] = []
        if dtype == 3 and ent.dxf.hasattr("defpoint") and ent.dxf.hasattr("defpoint4"):
            p1, p4 = ent.dxf.defpoint, ent.dxf.defpoint4
            mx = 0.5 * (float(p1.x) + float(p4.x)) * rev_scale_mm
            my = 0.5 * (float(p1.y) + float(p4.y)) * rev_scale_mm
            for ch, cx, cy, cr in rev_all_circles:
                cdist = hypot(mx - cx, my - cy)
                if cdist <= max(0.15, cr * 0.12):
                    cands.append((ch, cx, cy, cr, cdist))
        elif dtype == 4 and ent.dxf.hasattr("defpoint"):
            p1 = ent.dxf.defpoint
            cx_cand, cy_cand = float(p1.x) * rev_scale_mm, float(p1.y) * rev_scale_mm
            for ch, cx, cy, cr in rev_all_circles:
                cdist = hypot(cx_cand - cx, cy_cand - cy)
                if cdist <= max(0.15, cr * 0.12):
                    cands.append((ch, cx, cy, cr, cdist))

        if not cands:
            continue

        matched_circle: tuple[str, float, float, float] | None = None
        base_dim = base_dims_by_handle.get(eh)
        base_ref_mm: float | None = None
        if base_dim is not None:
            try:
                bm = float(base_dim.get_measurement()) * base_scale_mm
                if bm > 0:
                    base_ref_mm = bm
            except Exception:
                pass
            if base_ref_mm is None:
                btxt = str(base_dim.dxf.get("text", "")).strip()
                if btxt and btxt != "<>":
                    bnom = re.split(r"±|\(", btxt, maxsplit=1)[0]
                    bnom = re.sub(r"^\s*\d+\s*[×xX*-]\s*", "", bnom)
                    bnums = [float(t) for t in re.findall(r"(?<![A-Za-z0-9.])\d+(?:\.\d+)?(?![0-9.])", bnom)]
                    if bnums:
                        base_ref_mm = bnums[0] * base_scale_mm

        if base_ref_mm is not None:
            scored: list[tuple[float, float, str, float, float, float]] = []
            for ch, cx, cy, cr, cdist in cands:
                br = base_circles[ch][2] if ch in base_circles else cr
                b_exp = br if dtype == 4 else (2.0 * br)
                diff_b = abs(b_exp - base_ref_mm)
                if diff_b <= max(tol_mm * 3.0, base_ref_mm * 0.05, 0.25):
                    scored.append((diff_b, cdist, ch, cx, cy, cr))
            if scored:
                scored.sort(key=lambda item: (item[0], item[1]))
                _, _, m_ch, m_cx, m_cy, m_cr = scored[0]
                matched_circle = (m_ch, m_cx, m_cy, m_cr)
        elif len(cands) == 1:
            m_ch, m_cx, m_cy, m_cr, _ = cands[0]
            matched_circle = (m_ch, m_cx, m_cy, m_cr)
        else:
            # Disambiguate concentric circles for newly added dimensions via circumference point radius
            ref_pt = ent.dxf.defpoint4 if (dtype == 3 and ent.dxf.hasattr("defpoint4")) else ent.dxf.defpoint
            px_mm, py_mm = float(ref_pt.x) * rev_scale_mm, float(ref_pt.y) * rev_scale_mm
            cands_sorted = sorted(
                cands,
                key=lambda item: (abs(hypot(px_mm - item[1], py_mm - item[2]) - item[3]), item[4]),
            )
            m_ch, m_cx, m_cy, m_cr, _ = cands_sorted[0]
            matched_circle = (m_ch, m_cx, m_cy, m_cr)

        if matched_circle is None:
            continue

        ch, _, _, cr = matched_circle
        expected_mm = cr if dtype == 4 else (2.0 * cr)
        expected_nominal_mm = expected_mm * dim_lfac
        checked_dims += 1
        try:
            meas_mm = float(ent.get_measurement()) * rev_scale_mm
            if abs(meas_mm - expected_mm) > max(tol_mm * 2.0, 0.12):
                dim_mismatches.append(f"DIM#{eh}->Circle#{ch}(meas={meas_mm:.2f} vs geom={expected_mm:.2f})")
                continue
        except Exception:
            pass

        if raw_txt and raw_txt != "<>":
            base_nom = re.split(r"±|\(", raw_txt, maxsplit=1)[0]
            base_nom = re.sub(r"^\s*\d+\s*[×xX*-]\s*", "", base_nom)
            nums = [float(t) for t in re.findall(r"(?<![A-Za-z0-9.])\d+(?:\.\d+)?(?![0-9.])", base_nom)]
            if nums and not any(
                abs(v * rev_scale_mm - expected_nominal_mm) <= max(tol_mm * 2.0 * dim_lfac, 0.15)
                for v in nums
            ):
                dim_mismatches.append(
                    f"DIM#{eh}->Circle#{ch}(text={raw_txt!r} vs nominal={expected_nominal_mm:.2f})"
                )

    if dim_mismatches:
        return False, f"孔径修改后关联尺寸未同步更新: {dim_mismatches}"
    return (
        True,
        f"已核实 {len(changed_handles)} 处变更圆孔孔心零偏移、未选圆孔零误改，且 {checked_dims} 处关联标注实测一致",
    )


def _expand_leaf_primitives_with_boxes(
    ent: Any,
    scale_mm: float,
    out: list[tuple[tuple[Any, ...], tuple[float, float, float, float]]],
    *,
    doc: Any | None = None,
    depth: int = 0,
    max_depth: int = 14,
    parent_layer: str = "0",
) -> bool:
    """Recursively expand `ent` (including MINSERT array cells & nested blocks) into leaf WCS signatures & boxes.

    Returns ``True`` if expansion succeeded cleanly, or ``False`` if nesting exceeded ``max_depth``.
    """
    if depth >= max_depth:
        return False
    doc_obj = doc if doc is not None else getattr(ent, "doc", None)
    dt = ent.dxftype()
    if dt == "INSERT":
        raw_ins_layer = str(ent.dxf.get("layer", "0") or "0")
        eff_ins_layer = parent_layer if (raw_ins_layer == "0" and parent_layer != "0") else raw_ins_layer
        rows = max(1, int(ent.dxf.get("row_count", 1) or 1))
        cols = max(1, int(ent.dxf.get("column_count", 1) or 1))
        cells = [ent]
        if rows * cols > 1:
            try:
                mc = list(ent.multi_insert())
                if mc:
                    cells = mc
            except Exception:
                pass
        bname = str(ent.dxf.get("name", "") or "")
        blk_def = None
        if doc_obj is not None and bname:
            canon = next((str(b.name) for b in doc_obj.blocks if str(b.name).casefold() == bname.casefold()), None)
            if canon is not None:
                blk_def = doc_obj.blocks.get(canon)
        for cell in cells:
            sx = abs(float(cell.dxf.get("xscale", 1.0) or 1.0))
            sy = abs(float(cell.dxf.get("yscale", 1.0) or 1.0))
            has_nested_arr = bool(
                blk_def is not None
                and not getattr(blk_def, "is_xref", False)
                and any(
                    be.dxftype() == "INSERT"
                    and max(1, int(be.dxf.get("row_count", 1) or 1))
                    * max(1, int(be.dxf.get("column_count", 1) or 1))
                    > 1
                    for be in blk_def
                )
            )
            v_ents: list[Any] = []
            if has_nested_arr and blk_def is not None and (not isclose(sx, 1.0, abs_tol=1e-4) or not isclose(sy, 1.0, abs_tol=1e-4)):
                m44 = cell.matrix44()
                for be in blk_def:
                    if not be.is_alive:
                        continue
                    sub_cells = [be]
                    if be.dxftype() == "INSERT":
                        b_rows = max(1, int(be.dxf.get("row_count", 1) or 1))
                        b_cols = max(1, int(be.dxf.get("column_count", 1) or 1))
                        if b_rows * b_cols > 1:
                            try:
                                b_mc = list(be.multi_insert())
                                if b_mc:
                                    sub_cells = b_mc
                            except Exception:
                                pass
                    for sc in sub_cells:
                        cp = sc.copy()
                        cp.transform(m44)
                        v_ents.append(cp)
            else:
                try:
                    v_ents = list(cell.virtual_entities())
                except Exception:
                    v_ents = []
            for ve in v_ents:
                if not _expand_leaf_primitives_with_boxes(
                    ve,
                    scale_mm,
                    out,
                    doc=doc_obj,
                    depth=depth + 1,
                    max_depth=max_depth,
                    parent_layer=eff_ins_layer,
                ):
                    return False
        return True

    raw_lyr = str(ent.dxf.get("layer", "0") or "0")
    lyr = (parent_layer if (raw_lyr == "0" and parent_layer != "0") else raw_lyr).upper()
    q = lambda v: round(float(v) * scale_mm, 2)
    if dt == "CIRCLE":
        cx, cy = _circle_wcs_center(ent)
        r = float(ent.dxf.radius)
        sig: tuple[Any, ...] = ("CIRCLE", lyr, q(cx), q(cy), q(r))
        b = (cx - r, cy - r, cx + r, cy + r)
        out.append((sig, b))
        return True
    if dt == "ARC":
        cx, cy = _circle_wcs_center(ent)
        r = float(ent.dxf.radius)
        sa = round(float(ent.dxf.start_angle) % 360.0, 1)
        ea = round(float(ent.dxf.end_angle) % 360.0, 1)
        ext = bbox.extents([ent])
        b = (
            (float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y))
            if ext.has_data
            else (cx - r, cy - r, cx + r, cy + r)
        )
        out.append((("ARC", lyr, q(cx), q(cy), q(r), sa, ea), b))
        return True
    if dt == "LINE":
        s, e = ent.dxf.start, ent.dxf.end
        p1 = (q(s.x), q(s.y))
        p2 = (q(e.x), q(e.y))
        pts_ord = tuple(sorted((p1, p2)))
        b = (min(float(s.x), float(e.x)), min(float(s.y), float(e.y)), max(float(s.x), float(e.x)), max(float(s.y), float(e.y)))
        out.append((("LINE", lyr, pts_ord), b))
        return True
    if dt == "LWPOLYLINE":
        pts = [(float(x), float(y)) for x, y in ent.get_points("xy")]
        if pts:
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            sig = ("LWPOLYLINE", lyr, bool(ent.closed), tuple((q(x), q(y)) for x, y in pts))
            out.append((sig, (min(xs), min(ys), max(xs), max(ys))))
        return True
    try:
        ext = bbox.extents([ent])
    except Exception:
        return True
    if ext.has_data:
        b = (float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y))
        txt_part = _extract_entity_text(ent).strip() if dt in {"TEXT", "MTEXT", "DIMENSION"} else ""
        sig = (dt, lyr, txt_part, q(b[0]), q(b[1]), q(b[2]), q(b[3]))
        out.append((sig, b))
    return True


def _translate_leaf_signature_mm(sig: tuple[Any, ...], dx_mm: float, dy_mm: float) -> tuple[Any, ...]:
    kind = sig[0]
    if kind == "CIRCLE":
        _, lyr, cx, cy, r = sig
        return ("CIRCLE", lyr, round(float(cx) + dx_mm, 2), round(float(cy) + dy_mm, 2), r)
    if kind == "ARC":
        _, lyr, cx, cy, r, sa, ea = sig
        return ("ARC", lyr, round(float(cx) + dx_mm, 2), round(float(cy) + dy_mm, 2), r, sa, ea)
    if kind == "LINE":
        _, lyr, pts_ord = sig
        shifted = tuple(sorted((round(float(px) + dx_mm, 2), round(float(py) + dy_mm, 2)) for px, py in pts_ord))
        return ("LINE", lyr, shifted)
    if kind == "LWPOLYLINE":
        _, lyr, closed, pts = sig
        shifted_p = tuple((round(float(px) + dx_mm, 2), round(float(py) + dy_mm, 2)) for px, py in pts)
        return ("LWPOLYLINE", lyr, closed, shifted_p)
    if len(sig) == 7:
        dt, lyr, txt_p, x0, y0, x1, y1 = sig
        return (
            dt,
            lyr,
            txt_p,
            round(float(x0) + dx_mm, 2),
            round(float(y0) + dy_mm, 2),
            round(float(x1) + dx_mm, 2),
            round(float(y1) + dy_mm, 2),
        )
    return sig


def _leaf_sigs_close_mm(a: tuple[Any, ...], b: tuple[Any, ...], tol_mm: float) -> bool:
    if a == b:
        return True
    if len(a) != len(b) or a[0] != b[0] or a[1] != b[1]:
        return False
    kind = a[0]
    eff_tol = max(float(tol_mm), 0.05)
    if kind == "CIRCLE":
        return hypot(float(a[2]) - float(b[2]), float(a[3]) - float(b[3])) <= eff_tol and abs(float(a[4]) - float(b[4])) <= eff_tol
    if kind == "ARC":
        return (
            hypot(float(a[2]) - float(b[2]), float(a[3]) - float(b[3])) <= eff_tol
            and abs(float(a[4]) - float(b[4])) <= eff_tol
            and abs((float(a[5]) - float(b[5]) + 180.0) % 360.0 - 180.0) <= 0.5
            and abs((float(a[6]) - float(b[6]) + 180.0) % 360.0 - 180.0) <= 0.5
        )
    if kind == "LINE":
        pa, pb = a[2], b[2]
        return (
            hypot(float(pa[0][0]) - float(pb[0][0]), float(pa[0][1]) - float(pb[0][1])) <= eff_tol
            and hypot(float(pa[1][0]) - float(pb[1][0]), float(pa[1][1]) - float(pb[1][1])) <= eff_tol
        )
    if kind == "LWPOLYLINE":
        if a[2] != b[2] or len(a[3]) != len(b[3]):
            return False
        return all(hypot(float(p1[0]) - float(p2[0]), float(p1[1]) - float(p2[1])) <= eff_tol for p1, p2 in zip(a[3], b[3]))
    if len(a) == 7:
        return a[2] == b[2] and all(abs(float(a[k]) - float(b[k])) <= eff_tol for k in range(3, 7))
    return False


def _cancel_matching_leaf_counters(
    expected_cnt: Counter[tuple[Any, ...]],
    actual_cnt: Counter[tuple[Any, ...]],
    tol_mm: float,
) -> tuple[Counter[tuple[Any, ...]], Counter[tuple[Any, ...]]]:
    rem_exp = expected_cnt - actual_cnt
    rem_act = actual_cnt - expected_cnt
    if not rem_exp or not rem_act:
        return rem_exp, rem_act
    act_Pool: list[tuple[Any, ...]] = list(rem_act.elements())
    unmatched_exp: Counter[tuple[Any, ...]] = Counter()
    for e_sig in rem_exp.elements():
        hit_idx = next((idx for idx, a_sig in enumerate(act_Pool) if _leaf_sigs_close_mm(e_sig, a_sig, tol_mm)), None)
        if hit_idx is not None:
            act_Pool.pop(hit_idx)
        else:
            unmatched_exp[e_sig] += 1
    return unmatched_exp, Counter(act_Pool)


def find_legitimate_group_callout_sync_handles(
    base_doc: Any,
    rev_doc: Any,
    region_box: Sequence[float],
    *,
    tolerance_mm: float = 0.25,
) -> set[str]:
    """Identify outside-box group callouts (`N×⌀D`) whose count legitimately decremented to `N - k` when `k` circles inside `region_box` changed."""
    bx0, by0, bx1, by1 = (
        min(float(region_box[0]), float(region_box[2])),
        min(float(region_box[1]), float(region_box[3])),
        max(float(region_box[0]), float(region_box[2])),
        max(float(region_box[1]), float(region_box[3])),
    )
    base_scale = _doc_scale_mm(int(getattr(base_doc, "units", 0) or 0))
    rev_scale = _doc_scale_mm(int(getattr(rev_doc, "units", 0) or 0))
    tol_mm = max(float(tolerance_mm), 0.1)
    tol_doc_b = tol_mm / max(base_scale, 1e-6)
    tol_doc_r = tol_mm / max(rev_scale, 1e-6)

    skip_layers = {"CENTER", "FRAME", "DIM", "HATCH", "TEXT"}
    base_ents = [e for e in base_doc.modelspace() if e.is_alive]
    rev_ents = [e for e in rev_doc.modelspace() if e.is_alive]
    _, base_circles = _collect_circles_with_virtual_mm(base_ents, base_scale, skip_layers)
    _, rev_circles = _collect_circles_with_virtual_mm(rev_ents, rev_scale, skip_layers)

    bx0_mm, by0_mm, bx1_mm, by1_mm = bx0 * base_scale, by0 * base_scale, bx1 * base_scale, by1 * base_scale
    rx0_mm, ry0_mm, rx1_mm, ry1_mm = bx0 * rev_scale, by0 * rev_scale, bx1 * rev_scale, by1 * rev_scale

    base_in_diams = [
        2.0 * r_mm
        for _, cx_mm, cy_mm, r_mm in base_circles
        if (bx0_mm - tol_mm) <= cx_mm <= (bx1_mm + tol_mm) and (by0_mm - tol_mm) <= cy_mm <= (by1_mm + tol_mm)
    ]
    rev_in_diams = [
        2.0 * r_mm
        for _, cx_mm, cy_mm, r_mm in rev_circles
        if (rx0_mm - tol_mm) <= cx_mm <= (rx1_mm + tol_mm) and (ry0_mm - tol_mm) <= cy_mm <= (ry1_mm + tol_mm)
    ]
    if not base_in_diams:
        return set()

    rev_by_h = {str(e.dxf.handle).upper(): e for e in rev_ents}
    synced: set[str] = set()
    single_diam_re = re.compile(r"(?:%%[cC]|[⌀∅ØøΦφФф])\s*(?P<val>\d+(?:\.\d+)?)")

    def _callout_txt(ent_obj: Any) -> str:
        if ent_obj.dxftype() == "MULTILEADER":
            try:
                mt = getattr(ent_obj.context, "mtext", None)
                return str(mt.default_content) if mt is not None else ""
            except Exception:
                return ""
        return _extract_entity_text(ent_obj)

    for b_ent in base_ents:
        dt = b_ent.dxftype()
        if dt not in {"DIMENSION", "MULTILEADER", "TEXT", "MTEXT"}:
            continue
        hu = str(b_ent.dxf.handle).upper()
        r_ent = rev_by_h.get(hu)
        if r_ent is None or r_ent.dxftype() != dt:
            continue
        if str(b_ent.dxf.get("layer", "")) != str(r_ent.dxf.get("layer", "")):
            continue
        b_txt = _callout_txt(b_ent).strip()
        r_txt = _callout_txt(r_ent).strip()
        if not b_txt or not r_txt or b_txt == r_txt:
            continue
        m_b = _GROUP_DIAM_CALLOUT_RE.match(b_txt)
        if not m_b:
            continue
        b_cnt = int(m_b.group("cnt"))
        if b_cnt < 2:
            continue
        sym_b = (m_b.group("sym") or "").strip().lower()
        val_b = float(m_b.group("val"))
        d_mm = (2.0 * val_b if sym_b == "r" else val_b) * base_scale

        in_b_cnt = sum(1 for dv in base_in_diams if abs(dv - d_mm) <= max(tol_mm, 0.05))
        in_r_cnt = sum(1 for dv in rev_in_diams if abs(dv - d_mm) <= max(tol_mm, 0.05))
        delta_cnt = in_b_cnt - in_r_cnt
        exp_rem = b_cnt - delta_cnt
        if delta_cnt < 1 or exp_rem < 1:
            continue

        # Ensure anchor stayed in place (if inside box and re-anchored, `pts_d` inside box handles it)
        bp = _entity_anchor_xy(b_ent)
        rp = _entity_anchor_xy(r_ent)
        if bp is not None and rp is not None:
            if hypot((rp[0] - bp[0]) * rev_scale, (rp[1] - bp[1]) * rev_scale) > max(1.0, tol_doc_b + tol_doc_r):
                continue

        m_r_grp = _GROUP_DIAM_CALLOUT_RE.match(r_txt)
        if exp_rem >= 2:
            if not m_r_grp or int(m_r_grp.group("cnt")) != exp_rem:
                continue
            sym_r = (m_r_grp.group("sym") or "").strip().lower()
            val_r = float(m_r_grp.group("val"))
            r_d_mm = (2.0 * val_r if sym_r == "r" else val_r) * rev_scale
            if abs(r_d_mm - d_mm) <= max(tol_mm, 0.05):
                synced.add(hu)
        else:
            if m_r_grp is not None:
                continue
            m_single = single_diam_re.search(r_txt)
            if m_single and abs(float(m_single.group("val")) * rev_scale - d_mm) <= max(tol_mm, 0.05):
                synced.add(hu)
    return synced


def verify_outside_region_geometry_preserved(
    base_doc: Any,
    rev_doc: Any,
    region_box: Sequence[float],
    *,
    tolerance_mm: float = 0.08,
    allowed_translate_mm: Sequence[float] | None = None,
) -> tuple[bool, str, list[str]]:
    """Verify that every leaf primitive not completely inside `region_box` is preserved in `rev_doc`."""
    bx0, by0, bx1, by1 = (
        min(float(region_box[0]), float(region_box[2])),
        min(float(region_box[1]), float(region_box[3])),
        max(float(region_box[0]), float(region_box[2])),
        max(float(region_box[1]), float(region_box[3])),
    )
    base_scale = _doc_scale_mm(int(getattr(base_doc, "units", 0) or 0))
    rev_scale = _doc_scale_mm(int(getattr(rev_doc, "units", 0) or 0))
    tol_doc = max(1e-3, float(tolerance_mm) / max(base_scale, 1e-6))

    def _is_inside_box(eb: tuple[float, float, float, float]) -> bool:
        return (
            eb[0] >= bx0 - tol_doc
            and eb[2] <= bx1 + tol_doc
            and eb[1] >= by0 - tol_doc
            and eb[3] <= by1 + tol_doc
        )

    base_leaves: list[tuple[tuple[Any, ...], tuple[float, float, float, float]]] = []
    for ent in base_doc.modelspace():
        if not ent.is_alive:
            continue
        if not _expand_leaf_primitives_with_boxes(ent, base_scale, base_leaves):
            return False, "基线图纸包含超深嵌套块，无法证明框外几何未受损", ["NESTED_BLOCK_DEPTH_EXCEEDED"]

    rev_leaves: list[tuple[tuple[Any, ...], tuple[float, float, float, float]]] = []
    for ent in rev_doc.modelspace():
        if not ent.is_alive:
            continue
        if not _expand_leaf_primitives_with_boxes(ent, rev_scale, rev_leaves):
            return False, "改后图纸包含超深嵌套块，无法证明框外几何未受损", ["NESTED_BLOCK_DEPTH_EXCEEDED"]

    base_out = Counter(sig for sig, eb in base_leaves if not _is_inside_box(eb))
    rev_out = Counter(sig for sig, eb in rev_leaves if not _is_inside_box(eb))

    missing_out, added_out = _cancel_matching_leaf_counters(base_out, rev_out, tolerance_mm)
    # Exempt straddling DIMENSION entities whose geometric definition point lay inside `region_box`
    # and were legitimately cleaned up or re-anchored when their carrier inside `region_box` changed
    if missing_out or added_out:
        group_sync_handles = find_legitimate_group_callout_sync_handles(
            base_doc, rev_doc, region_box, tolerance_mm=max(tolerance_mm, 0.25)
        )
        anchored_base_dim_sigs: Counter[tuple[Any, ...]] = Counter()
        anchored_base_dim_handles: set[str] = set()
        for ent in base_doc.modelspace():
            if not ent.is_alive:
                continue
            eh_u = str(ent.dxf.handle).upper()
            is_group_synced = eh_u in group_sync_handles
            is_anchored_dim = False
            if ent.dxftype() == "DIMENSION":
                pts_d = [
                    (float(getattr(ent.dxf, attr).x), float(getattr(ent.dxf, attr).y))
                    for attr in ("defpoint", "defpoint2", "defpoint3", "defpoint4")
                    if ent.dxf.hasattr(attr)
                ]
                is_anchored_dim = any(
                    bx0 - tol_doc <= px <= bx1 + tol_doc and by0 - tol_doc <= py <= by1 + tol_doc for px, py in pts_d
                )
            if is_anchored_dim or is_group_synced:
                tmp_l: list[tuple[tuple[Any, ...], tuple[float, float, float, float]]] = []
                _expand_leaf_primitives_with_boxes(ent, base_scale, tmp_l)
                for sig_d, eb_d in tmp_l:
                    if not _is_inside_box(eb_d):
                        anchored_base_dim_sigs[sig_d] += 1
                        anchored_base_dim_handles.add(eh_u)
        if anchored_base_dim_sigs and missing_out:
            _, rem_missing = _cancel_matching_leaf_counters(anchored_base_dim_sigs, missing_out, tolerance_mm)
            missing_out = rem_missing
        base_handle_set = {
            str(ent.dxf.handle).upper()
            for ent in base_doc.modelspace()
            if ent.is_alive
        }
        if added_out:
            updated_dim_sigs: Counter[tuple[Any, ...]] = Counter()
            for ent in rev_doc.modelspace():
                if not ent.is_alive:
                    continue
                eh_r = str(ent.dxf.handle).upper()
                is_spawned_in_box_dim = False
                if eh_r not in base_handle_set and ent.dxftype() == "DIMENSION" and ent.dxf.hasattr("defpoint"):
                    dp = ent.dxf.defpoint
                    if bx0 - tol_doc <= float(dp.x) <= bx1 + tol_doc and by0 - tol_doc <= float(dp.y) <= by1 + tol_doc:
                        is_spawned_in_box_dim = True
                if eh_r in anchored_base_dim_handles or is_spawned_in_box_dim:
                    tmp_r: list[tuple[tuple[Any, ...], tuple[float, float, float, float]]] = []
                    _expand_leaf_primitives_with_boxes(ent, rev_scale, tmp_r)
                    for sig_r, eb_r in tmp_r:
                        if not _is_inside_box(eb_r):
                            updated_dim_sigs[sig_r] += 1
            if updated_dim_sigs:
                _, rem_added = _cancel_matching_leaf_counters(updated_dim_sigs, added_out, tolerance_mm)
                added_out = rem_added

    if added_out and allowed_translate_mm is not None and len(allowed_translate_mm) >= 2:
        dx_mm = float(allowed_translate_mm[0])
        dy_mm = float(allowed_translate_mm[1])
        permitted_moved_from_in = Counter(
            _translate_leaf_signature_mm(sig, dx_mm, dy_mm)
            for sig, eb in base_leaves
            if _is_inside_box(eb)
        )
        # Subtract any `added_out` item that legitimately originated inside `region_box` and translated by `(dx_mm, dy_mm)`
        _, remaining_unexpected_out = _cancel_matching_leaf_counters(permitted_moved_from_in, added_out, tolerance_mm)
        added_out = remaining_unexpected_out

    violations: list[str] = []
    for sig, cnt in list(missing_out.items())[:8]:
        violations.append(f"lost_outside_box(count={cnt}, geom={sig})")
    for sig, cnt in list(added_out.items())[:8]:
        violations.append(f"added_outside_box(count={cnt}, geom={sig})")

    if violations:
        return (
            False,
            f"检测到选区框外几何发生意外删除或变动（共 {sum(missing_out.values()) + sum(added_out.values())} 处）：{violations[:4]}",
            violations,
        )
    return True, f"已核实选区框外全部 {sum(base_out.values())} 处底层几何图元与嵌套阵列单元 100% 完好保留", []
