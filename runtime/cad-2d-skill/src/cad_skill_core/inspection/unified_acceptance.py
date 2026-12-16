"""Unified Tiered Acceptance & Verification Entrypoint (`cad-unified-acceptance/v1`).

Connects dispersed verification capabilities into one deterministic, hash-bound report
shared identically across CLI (`cad-skill acceptance`), MCP (`cad_score_drawing` +
`cad://tasks/{task_id}/acceptance`), HTTP (`/api/v1/tasks/acceptance`), and Studio 2.0:

1. `artifact_hash_freshness`: Detects drawings modified after `revision-report.json`,
   `comment-ledger.json`, `comment-report.json`, `delivery-evidence.json`, or a prior
   `acceptance-report.json` was issued (prevents reusing stale sign-offs).
2. `geometry_and_dimension_truth`: Reopens DXF, runs `ezdxf` audit + `audit_legacy_dxf`,
   and cross-checks displayed `DIMENSION` / diameter leader numbers against true measured
   definition geometry and concentric `CIRCLE`/`ARC` entities (catches fake text overrides).
3. `modification_scope_untouched`: Verifies via `compare_untouched` + `local_review` that
   revisions only mutated authorized handles/regions without collateral entity damage.
4. `cross_drawing_set_consistency`: Runs physical geometry measurement across mating sheets
   (`check_drawing_set` on `cad-drawing-set/v1` manifests).
5. `comment_ledger_verification`: Validates hash-bound `cad-comment-ledger/v1` review items,
   surfacing unverified `manual_checks` as `pending_confirmation` with explicit missing evidence.
6. `formal_dwg_pdf_delivery`:
   - In `tier="light"` (daily revision): marks native DWG/PDF checks as `pending_confirmation`
     (not required to pass `light`, while transparently listing missing formal evidence) unless
     fresh passing `delivery-evidence.json` already exists.
   - In `tier="delivery"` (formal sign-off): requires all 4 native DWG/PDF delivery evidences
     (`dwg_reopen_audit`, `representative_object_editability`, `dxf_readback_equivalence`,
     `pdf_independent_replot_compare`) bound to current file SHA-256 digests.
"""

from __future__ import annotations

from collections import Counter, OrderedDict
from collections.abc import Sequence
import copy
from datetime import datetime, timezone
import hashlib
import inspect
import json
from math import cos, hypot, isfinite, radians, sin
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import tempfile
import threading
from typing import Any, Literal

import ezdxf

from cad_skill_core.cad_drivers.delivery_evidence import (
    ALL_FORMAL_DELIVERY_CHECKS,
    publish_companion_evidence,
    run_formal_delivery_verification,
    verify_delivery_evidence_freshness,
)
from cad_skill_core.dxf_safety import (
    _SHARED_LEGACY_AUDIT_CACHE,
    dxf_file_content_key,
    read_dxf_readonly_cached,
)
from cad_skill_core.inspection.legacy_audit import (
    _MTEXT_CTRL_RE,
    _mm_to_doc_units,
    _parse_displayed_nominal,
    LegacyAuditIssue,
    audit_legacy_dxf,
)
from cad_skill_core.revision.common import (
    RevisionError,
    compare_untouched,
    sha256_file,
    snapshot_modelspace,
)
from cad_skill_core.revision.drawing_set import check_drawing_set, measure_feature
from cad_skill_core.inspection.project_editability import load_project_rules, project_editability_check
from cad_skill_core.revision.ledger import carried_ledger, check_ledger, validate_ledger
from cad_skill_core.revision.local_review import analyze_documents
from cad_skill_core.revision.post_verify import (
    PostConditionSpec,
    resolve_effective_dimlfac,
    verify_revision_post_conditions,
)

UNIFIED_ACCEPTANCE_SCHEMA = "cad-unified-acceptance/v1"
AcceptanceTier = Literal["light", "delivery"]
CheckStatus = Literal["passed", "failed", "pending_confirmation"]

_DIAMETER_TOKEN_RE = re.compile(
    r"(?:(?P<count>\d+)\s*[xX×\-]\s*)?(?:%%[cC]|[⌀∅ØøΦφ])\s*(?P<dia>\d+(?:\.\d+)?)"
)


def _discover_companion_file(base_dir: Path, candidates: Sequence[str]) -> Path | None:
    root = base_dir.resolve()
    for name in candidates:
        p = base_dir / name
        try:
            rp = p.resolve()
        except OSError:
            continue
        if rp.is_relative_to(root) and rp.is_file():
            return rp
    return None


def _circle_wcs_xy(ent: Any) -> tuple[float, float]:
    try:
        wc = ent.ocs().to_wcs(ent.dxf.center)
        return float(wc.x), float(wc.y)
    except Exception:
        c = ent.dxf.center
        return float(c.x), float(c.y)


def _resolve_contained_secondary_path(
    raw_path_value: Any,
    *,
    report_dir: Path,
    allow_parent_workspace: bool = False,
    extra_roots: Sequence[Path] = (),
) -> Path | None:
    """Resolve a secondary path from a JSON report while blocking `..` traversal and symlink escapes."""
    if not isinstance(raw_path_value, str):
        return None
    s = raw_path_value.strip()
    if not s or "\x00" in s:
        return None
    norm_parts = Path(s.replace("\\", "/")).parts
    if ".." in norm_parts:
        return None

    report_root = report_dir.resolve()
    raw_p = Path(s).expanduser()
    is_abs = raw_p.is_absolute() or PureWindowsPath(s).is_absolute()
    if not is_abs:
        try:
            resolved = (report_dir / raw_p).resolve()
        except OSError:
            return None
        return resolved if resolved.is_relative_to(report_root) else None

    try:
        if raw_p.is_symlink():
            parent_res = raw_p.parent.resolve()
            resolved = raw_p.resolve()
            if not resolved.is_relative_to(parent_res):
                return None
        else:
            resolved = raw_p.resolve()
    except OSError:
        return None

    allowed_roots: list[Path] = [report_root, *(r.resolve() for r in extra_roots)]
    if allow_parent_workspace:
        allowed_roots.append(report_root.parent.resolve())
        if report_root.name in {"output", "revised", "work"} and (report_root.parent.parent / "tasks").is_dir():
            allowed_roots.append(report_root.parent.parent.resolve())
    return resolved if any(resolved.is_relative_to(root) for root in allowed_roots) else None


def _measure_dimension_wcs_fallback(ent: Any, dimlfac: float) -> float | None:
    """Fallback WCS definition-point measurement when strict planar `measure_feature` rejects an entity."""
    dtype = int(ent.dxf.get("dimtype", 0)) & 7
    if dtype in {0, 1} and ent.dxf.hasattr("defpoint2") and ent.dxf.hasattr("defpoint3"):
        p2, p3 = ent.dxf.defpoint2, ent.dxf.defpoint3
        if dtype == 1:
            d = hypot(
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
            d = proj if proj > 1e-9 else hypot(dx, dy)
        if isfinite(d) and d > 1e-9:
            return d * dimlfac
    elif dtype in {3, 4} and ent.dxf.hasattr("defpoint") and ent.dxf.hasattr("defpoint4"):
        p0, p4 = ent.dxf.defpoint, ent.dxf.defpoint4
        d = hypot(
            float(p4.x) - float(p0.x),
            float(p4.y) - float(p0.y),
            float(p4.z) - float(p0.z),
        )
        if isfinite(d) and d > 1e-9:
            return d * dimlfac
    elif dtype in {2, 5}:
        try:
            gm = ent.get_measurement()
            if isinstance(gm, (int, float)) and isfinite(gm) and float(gm) > 1e-9:
                return float(gm)
        except Exception:
            pass
    return None


def _extract_leader_landing_and_text(ent: Any) -> tuple[str, list[tuple[float, float]]]:
    dt = ent.dxftype()
    pts: list[tuple[float, float]] = []
    txt = ""
    if dt == "MULTILEADER":
        try:
            ctx = ent.context
            if ctx.mtext is not None:
                txt = ctx.mtext.default_content or ""
            for leader_data in getattr(ctx, "leaders", ()):
                for line_data in getattr(leader_data, "lines", ()):
                    verts = getattr(line_data, "vertices", ())
                    if verts:
                        v0 = verts[0]
                        pts.append((float(v0.x), float(v0.y)))
        except Exception:
            pass
    elif dt == "LEADER":
        try:
            verts = list(ent.vertices)
            if verts:
                pts.append((float(verts[0][0]), float(verts[0][1])))
        except Exception:
            pass
    return _MTEXT_CTRL_RE.sub("", txt).strip(), pts


_GROUP_MULT_DIAM_RE = re.compile(
    r"^\s*(?P<cnt>\d+)\s*[×xX*-]\s*(?P<sym>(?:%%[cC]|[⌀∅ØøΦφФфRr])\s*)?(?P<val>\d+(?:\.\d+)?)"
)


def _iter_virtual_geom_primitives(ent: Any, depth: int = 0) -> list[Any]:
    if depth >= 12:
        return []
    out: list[Any] = []
    dt = ent.dxftype()
    if dt == "INSERT":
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
        for cell in cells:
            try:
                v_ents = list(cell.virtual_entities())
            except Exception:
                continue
            for ve in v_ents:
                if ve.dxftype() == "INSERT":
                    out.extend(_iter_virtual_geom_primitives(ve, depth + 1))
                else:
                    out.append(ve)
    elif dt == "LWPOLYLINE":
        try:
            out.extend(list(ent.virtual_entities()))
        except Exception:
            pass
    return out


def _extract_rendered_dim_block_nominal(
    doc: ezdxf.document.Drawing, dim_ent: Any, measured_value: float, *, include_ez: bool = False,
) -> float | None:
    ds_name = str(dim_ent.dxf.get("dimstyle", "") or "")
    if not include_ez and ds_name.upper().startswith("EZ"):
        return None
    if not include_ez and hasattr(dim_ent, "get_dim_style"):
        try:
            ds_obj = dim_ent.get_dim_style()
            if ds_obj is not None and str(ds_obj.dxf.get("name", "")).upper().startswith("EZ"):
                return None
        except Exception:
            pass
    bname = str(dim_ent.dxf.get("geometry", "") or "")
    if not bname or bname not in doc.blocks:
        return None
    blk = doc.blocks.get(bname)
    for be in blk:
        bdt = be.dxftype()
        if bdt == "TEXT":
            raw_b = str(be.dxf.get("text", "") or "")
        elif bdt == "MTEXT":
            raw_b = be.plain_text()
        else:
            continue
        val_b, is_thr_b = _parse_displayed_nominal(raw_b, measured_value=measured_value)
        if val_b is not None and not is_thr_b:
            return val_b
    return None


def _cross_check_geometry_associations(
    doc: ezdxf.document.Drawing,
    *,
    abs_tol: float = 0.2,
    rel_tol: float = 0.02,
    unverified_out: list[dict[str, Any]] | None = None,
    verify_mm_display: bool = False,
) -> list[dict[str, Any]]:
    """Verify native DIMENSIONs, group callouts, HATCH hole islands, and leader callouts against modelspace geometry."""
    insunits = int(getattr(doc, "units", 0) or 0)
    abs_tol_doc = _mm_to_doc_units(abs_tol, insunits)
    concentric_tol_doc = _mm_to_doc_units(1.0, insunits)
    landing_tol_doc = _mm_to_doc_units(0.6, insunits)
    neighborhood_tol_doc = _mm_to_doc_units(1.5, insunits)
    min_rad_doc = min(1e-6, _mm_to_doc_units(1e-4, insunits))

    msp = doc.modelspace()
    alive: list[Any] = []
    has_dim = False
    has_mleader = False
    has_circle_source = False
    for e_scan in msp:
        if not e_scan.is_alive:
            continue
        alive.append(e_scan)
        dt_s = e_scan.dxftype()
        if dt_s == "DIMENSION":
            has_dim = True
        elif dt_s == "MULTILEADER":
            has_mleader = True
        elif dt_s in {"CIRCLE", "ARC", "LWPOLYLINE", "INSERT"}:
            has_circle_source = True
    if not has_dim and not has_mleader and not has_circle_source:
        return []

    circles = [
        e
        for e in alive
        if e.dxftype() in {"CIRCLE", "ARC"}
        and e.dxf.hasattr("center")
        and e.dxf.hasattr("radius")
        and float(e.dxf.radius) > min_rad_doc
    ]
    circle_wcs_map: dict[str, tuple[float, float]] = {
        str(c.dxf.handle).upper(): _circle_wcs_xy(c) for c in circles
    }

    # Collect all circular/arc carriers `(handle, cx, cy, radius, is_solid_circle)` (including bulge arcs & INSERT virtuals)
    # plus all linear segments `(ax, ay, bx, by, seg_len, handle)` and geometric feature points for orphan/span checks.
    skip_solid_layers = {"CENTER", "FRAME", "BORDER", "TITLE", "DIM", "HATCH", "TEXT"}
    all_circle_carriers: list[tuple[str, float, float, float, bool]] = []
    solid_circles_list: list[tuple[str, float, float, float]] = []
    geom_segments: list[tuple[float, float, float, float, float, str]] = []
    geom_feature_pts: list[tuple[float, float]] = []
    geom_feature_circles: list[tuple[float, float, float]] = []

    for ent in alive:
        dt = ent.dxftype()
        if dt in {"DIMENSION", "LEADER", "MULTILEADER", "TEXT", "MTEXT", "HATCH"}:
            continue
        if dt == "LINE" and not has_dim:
            continue
        eh = str(ent.dxf.handle).upper()
        lyr_u = str(ent.dxf.get("layer", "") or "").upper()
        if dt in {"CIRCLE", "ARC"} and ent.dxf.hasattr("center") and ent.dxf.hasattr("radius"):
            r_v = float(ent.dxf.radius)
            if r_v > min_rad_doc:
                cx_v, cy_v = circle_wcs_map.get(eh, _circle_wcs_xy(ent))
                is_solid_c = (dt == "CIRCLE") and (lyr_u not in skip_solid_layers)
                all_circle_carriers.append((eh, cx_v, cy_v, r_v, is_solid_c))
                geom_feature_pts.extend([(cx_v, cy_v), (cx_v - r_v, cy_v), (cx_v + r_v, cy_v), (cx_v, cy_v - r_v), (cx_v, cy_v + r_v)])
                geom_feature_circles.append((cx_v, cy_v, r_v))
                if dt == "ARC":
                    sa_r = radians(float(ent.dxf.get("start_angle", 0.0)))
                    ea_r = radians(float(ent.dxf.get("end_angle", 0.0)))
                    geom_feature_pts.extend(
                        [
                            (cx_v + r_v * cos(sa_r), cy_v + r_v * sin(sa_r)),
                            (cx_v + r_v * cos(ea_r), cy_v + r_v * sin(ea_r)),
                        ]
                    )
                if is_solid_c:
                    solid_circles_list.append((eh, cx_v, cy_v, r_v))
        elif dt == "LINE":
            sx, sy = float(ent.dxf.start.x), float(ent.dxf.start.y)
            ex, ey = float(ent.dxf.end.x), float(ent.dxf.end.y)
            sl = hypot(ex - sx, ey - sy)
            geom_feature_pts.extend([(sx, sy), (ex, ey)])
            if sl > 1e-9:
                geom_segments.append((sx, sy, ex, ey, sl, eh))
        elif dt in {"LWPOLYLINE", "INSERT"}:
            if dt == "LWPOLYLINE":
                for vx, vy in ent.get_points("xy"):
                    geom_feature_pts.append((float(vx), float(vy)))
            elif dt == "INSERT" and ent.dxf.hasattr("insert"):
                geom_feature_pts.append((float(ent.dxf.insert.x), float(ent.dxf.insert.y)))
            for ve in _iter_virtual_geom_primitives(ent):
                vdt = ve.dxftype()
                vl_u = str(ve.dxf.get("layer", lyr_u) or lyr_u)
                if vl_u == "0" and lyr_u and lyr_u != "0":
                    vl_u = lyr_u
                vl_u = vl_u.upper()
                if vdt in {"CIRCLE", "ARC"} and ve.dxf.hasattr("center") and ve.dxf.hasattr("radius"):
                    vr = float(ve.dxf.radius)
                    if vr > min_rad_doc:
                        vcx, vcy = _circle_wcs_xy(ve)
                        is_sc = (vdt == "CIRCLE") and (vl_u not in skip_solid_layers)
                        all_circle_carriers.append((eh, vcx, vcy, vr, is_sc))
                        geom_feature_pts.extend([(vcx, vcy), (vcx - vr, vcy), (vcx + vr, vcy), (vcx, vcy - vr), (vcx, vcy + vr)])
                        geom_feature_circles.append((vcx, vcy, vr))
                        if is_sc:
                            solid_circles_list.append((eh, vcx, vcy, vr))
                elif vdt == "LINE":
                    vsx, vsy = float(ve.dxf.start.x), float(ve.dxf.start.y)
                    vex, vey = float(ve.dxf.end.x), float(ve.dxf.end.y)
                    vsl = hypot(vex - vsx, vey - vsy)
                    geom_feature_pts.extend([(vsx, vsy), (vex, vey)])
                    if vsl > 1e-9:
                        geom_segments.append((vsx, vsy, vex, vey, vsl, eh))
        else:
            try:
                from ezdxf import bbox as _ez_bbox

                ext_g = _ez_bbox.extents([ent])
                if ext_g.has_data:
                    geom_feature_pts.extend(
                        [
                            (float(ext_g.extmin.x), float(ext_g.extmin.y)),
                            (float(ext_g.extmax.x), float(ext_g.extmax.y)),
                            (float(ext_g.extmin.x), float(ext_g.extmax.y)),
                            (float(ext_g.extmax.x), float(ext_g.extmin.y)),
                        ]
                    )
            except Exception:
                pass

    part_polys_doc: list[Any] = []
    if solid_circles_list:
        try:
            from cad_skill_core.revision.post_verify import _extract_part_contours_2d

            part_polys_doc = _extract_part_contours_2d(doc)
        except Exception:
            part_polys_doc = []

    def _count_matching_solid_circles_doc(exp_r_doc: float, anchor_xy: tuple[float, float] | None) -> int:
        r_tol_d = max(abs_tol_doc, exp_r_doc * rel_tol)
        if anchor_xy is not None and part_polys_doc:
            from cad_skill_core.revision.post_verify import _point_in_poly_2d

            ax, ay = anchor_xy
            for _, poly, (px0, py0, px1, py1) in part_polys_doc:
                pad_d = max(_mm_to_doc_units(30.0, insunits), exp_r_doc * 8.0)
                if _point_in_poly_2d(ax, ay, poly) or (px0 - pad_d <= ax <= px1 + pad_d and py0 - pad_d <= ay <= py1 + pad_d):
                    has_any_circle_in_part = any(_point_in_poly_2d(cx_s, cy_s, poly) for _, cx_s, cy_s, _ in solid_circles_list)
                    if has_any_circle_in_part:
                        return sum(
                            1
                            for _, cx_s, cy_s, cr_s in solid_circles_list
                            if abs(cr_s - exp_r_doc) <= r_tol_d and _point_in_poly_2d(cx_s, cy_s, poly)
                        )
        return sum(1 for _, _, _, cr_s in solid_circles_list if abs(cr_s - exp_r_doc) <= r_tol_d)

    def _has_feature_along_axis(px: float, py: float, ux: float, uy: float, tol_proj: float) -> bool:
        target_s = px * ux + py * uy
        for fx, fy in geom_feature_pts:
            if abs((fx * ux + fy * uy) - target_s) <= tol_proj:
                return True
        for fcx, fcy, fr in geom_feature_circles:
            cs = fcx * ux + fcy * uy
            if abs(cs - target_s) <= tol_proj or abs((cs - fr) - target_s) <= tol_proj or abs((cs + fr) - target_s) <= tol_proj:
                return True
        return False

    doc_dimlfac_default = 1.0
    try:
        from cad_skill_core.revision.post_verify import resolve_document_dimlfac

        doc_dimlfac_default = resolve_document_dimlfac(doc)
    except Exception:
        doc_dimlfac_default = 1.0

    findings: list[dict[str, Any]] = []
    has_any_model_geometry = bool(geom_segments or all_circle_carriers or geom_feature_pts)

    # 1. Cross-check every DIMENSION entity (including default measurement `text=""` / `"<>"`),
    #    radial target circle existence, linear edge span consistency, and `N×⌀D` group counts!
    for ent in alive:
        if ent.dxftype() != "DIMENSION":
            continue
        handle = str(ent.dxf.handle).upper()
        raw_text = str(ent.dxf.get("text", "") or "")
        dtype = int(ent.dxf.get("dimtype", 0)) & 7

        dimlfac = 1.0 if dtype in {2, 5} else resolve_effective_dimlfac(doc, ent)

        true_def_val: float | None = None
        try:
            true_def_val = float(measure_feature(doc, {"handle": handle}, "dimension")) * dimlfac
        except Exception:
            true_def_val = _measure_dimension_wcs_fallback(ent, dimlfac)
        if true_def_val is None or true_def_val <= 1e-9:
            try:
                gm_raw = ent.get_measurement()
                if isinstance(gm_raw, (int, float)) and isfinite(gm_raw) and float(gm_raw) > 1e-9:
                    true_def_val = float(gm_raw) * (1.0 if dtype in {2, 5} else dimlfac)
            except Exception:
                pass

        cleaned_raw = _MTEXT_CTRL_RE.sub("", raw_text).strip()
        if true_def_val is None or true_def_val <= 1e-9:
            is_nontrivial = bool(
                (cleaned_raw and cleaned_raw != "<>")
                or dtype in {0, 1, 3, 4}
            )
            if is_nontrivial and unverified_out is not None:
                unverified_out.append(
                    {
                        "code": "UNVERIFIED_DIMENSION_GEOMETRY",
                        "handle": handle,
                        "dimtype": dtype,
                        "raw_text": raw_text,
                        "message_zh": (
                            f"标注 #{handle}（文字「{raw_text or '<>'}」，类型 {dtype}）无法从定义点提取有效几何实测值，需人工复核确认"
                        ),
                    }
                )
            continue

        displayed_val, is_thread = _parse_displayed_nominal(raw_text, measured_value=true_def_val)
        if is_thread:
            continue

        # When `dxf.text` is `""` or `"<>"`, inspect rendered `*D` block text (if present) and fall back to `true_def_val`
        # A prefix such as ⌀<> is expanded using the computed value by the parser.
        # In mm delivery also inspect what the anonymous dimension block actually plots.
        check_mm_block = verify_mm_display and insunits == 4 and dtype not in {2, 5}
        if displayed_val is None or (check_mm_block and "<>" in raw_text):
            blk_nom = _extract_rendered_dim_block_nominal(
                doc, ent, measured_value=true_def_val, include_ez=check_mm_block,
            )
            if blk_nom is not None:
                tol_b = max(abs_tol_doc * dimlfac, abs(blk_nom) * rel_tol)
                if abs(blk_nom - true_def_val) > tol_b:
                    findings.append(
                        {
                            "code": "DIMENSION_TEXT_GEOMETRY_MISMATCH",
                            "handle": handle,
                            "raw_text": raw_text,
                            "displayed_value": round(blk_nom, 6),
                            "measured_geometry_value": round(true_def_val, 6),
                            "delta": round(abs(blk_nom - true_def_val), 6),
                            "message_zh": (
                                f"默认测量标注 #{handle} 缓存几何块显示为 {blk_nom:g}，但定义点真实尺寸为 "
                                f"{true_def_val:.4g}（偏差 {abs(blk_nom - true_def_val):.4g}）"
                            ),
                        }
                    )
                    continue
        if displayed_val is None:
            effective_val = true_def_val
        else:
            tol = max(abs_tol_doc * dimlfac, abs(displayed_val) * rel_tol)
            if abs(displayed_val - true_def_val) > tol:
                findings.append(
                    {
                        "code": "DIMENSION_TEXT_GEOMETRY_MISMATCH",
                        "handle": handle,
                        "raw_text": raw_text,
                        "displayed_value": round(displayed_val, 6),
                        "measured_geometry_value": round(true_def_val, 6),
                        "delta": round(abs(displayed_val - true_def_val), 6),
                        "message_zh": (
                            f"标注 #{handle} 文字显示为 {displayed_val:g}，但定义点真实几何尺寸为 "
                            f"{true_def_val:.4g}（偏差 {abs(displayed_val - true_def_val):.4g}）"
                        ),
                    }
                )
                continue
            effective_val = displayed_val

        cleaned_txt = _MTEXT_CTRL_RE.sub("", raw_text).replace("%%c", "⌀").replace("%%C", "⌀")

        # 1a. Check `N×⌀D` / `N×RD` group callout multiplicity prefix `N` against surviving CIRCLEs!
        m_grp = _GROUP_MULT_DIAM_RE.match(cleaned_txt)
        if m_grp and solid_circles_list:
            sym_grp = (m_grp.group("sym") or "").strip()
            if sym_grp or dtype in {3, 4}:
                claimed_cnt = int(m_grp.group("cnt"))
                is_rad_grp = (dtype == 4) or sym_grp.upper().startswith("R")
                val_grp = float(m_grp.group("val"))
                exp_r_doc = (val_grp / dimlfac) if is_rad_grp else (val_grp / (2.0 * dimlfac))
                anc_xy_d: tuple[float, float] | None = None
                if ent.dxf.hasattr("text_midpoint"):
                    tm = ent.dxf.text_midpoint
                    anc_xy_d = (float(tm.x), float(tm.y))
                elif ent.dxf.hasattr("defpoint"):
                    dp = ent.dxf.defpoint
                    anc_xy_d = (float(dp.x), float(dp.y))
                actual_cnt = _count_matching_solid_circles_doc(exp_r_doc, anc_xy_d)
                if actual_cnt != claimed_cnt:
                    findings.append(
                        {
                            "code": "GROUP_CALLOUT_COUNT_MISMATCH",
                            "handle": handle,
                            "raw_text": raw_text,
                            "claimed_count": claimed_cnt,
                            "actual_circle_count": actual_cnt,
                            "nominal_diameter": round(2.0 * exp_r_doc * dimlfac, 6),
                            "message_zh": (
                                f"组标注 #{handle}「{cleaned_txt}」标称数量为 {claimed_cnt}，"
                                f"但图纸同组/同径存活圆孔数量为 {actual_cnt}"
                            ),
                        }
                    )

        # 1b. Radial / Diametric DIMENSION (`dtype in {3, 4}`): verify target circle exists & radius matches!
        if dtype in {3, 4} and ent.dxf.hasattr("defpoint"):
            p0 = ent.dxf.defpoint
            if dtype == 3 and ent.dxf.hasattr("defpoint4"):
                p4 = ent.dxf.defpoint4
                dcx = 0.5 * (float(p0.x) + float(p4.x))
                dcy = 0.5 * (float(p0.y) + float(p4.y))
                dim_r_geom = 0.5 * hypot(float(p4.x) - float(p0.x), float(p4.y) - float(p0.y))
            else:
                dcx, dcy = float(p0.x), float(p0.y)
                dim_r_geom = (
                    hypot(float(ent.dxf.defpoint4.x) - dcx, float(ent.dxf.defpoint4.y) - dcy)
                    if ent.dxf.hasattr("defpoint4")
                    else (effective_val / dimlfac)
                )
            c_tol = max(concentric_tol_doc, dim_r_geom * 0.12)
            concentric_carriers = [
                (ch_c, cx_c, cy_c, cr_c)
                for ch_c, cx_c, cy_c, cr_c, _ in all_circle_carriers
                if hypot(cx_c - dcx, cy_c - dcy) <= c_tol
            ]
            if not concentric_carriers:
                findings.append(
                    {
                        "code": "ORPHAN_RADIAL_DIMENSION",
                        "handle": handle,
                        "raw_text": raw_text,
                        "center": [round(dcx, 4), round(dcy, 4)],
                        "measured_geometry_value": round(effective_val, 6),
                        "message_zh": (
                            f"悬空孤儿径向/直径标注 #{handle}（值 {effective_val:g}）在圆心 ({dcx:.2f}, {dcy:.2f}) 处已无关联圆/圆弧图元"
                        ),
                    }
                )
                continue
            claimed_r_doc = (effective_val / dimlfac) if dtype == 4 else (effective_val / (2.0 * dimlfac))
            tol_r = max(abs_tol_doc, abs(claimed_r_doc) * rel_tol)
            if not any(abs(cr_c - claimed_r_doc) <= tol_r for _, _, _, cr_c in concentric_carriers):
                best_carrier = min(concentric_carriers, key=lambda item: abs(item[3] - claimed_r_doc))
                actual_val_c = (best_carrier[3] if dtype == 4 else 2.0 * best_carrier[3]) * dimlfac
                findings.append(
                    {
                        "code": "DIAMETER_DIM_CIRCLE_MISMATCH",
                        "handle": handle,
                        "circle_handle": best_carrier[0],
                        "displayed_value": round(effective_val, 6),
                        "actual_circle_diameter": round(2.0 * best_carrier[3] * dimlfac, 6),
                        "delta": round(abs(effective_val - actual_val_c), 6),
                        "message_zh": (
                            f"径向/直径标注 #{handle} 指示尺寸为 {effective_val:g}，但同心圆 #{best_carrier[0]} "
                            f"真实尺寸为 {actual_val_c:.4g}"
                        ),
                    }
                )
                continue

        # 1c. Linear DIMENSION (`dtype in {0, 1}`): check `⌀D` concentric circles, orphan endpoints, & edge span match!
        if dtype in {0, 1} and ent.dxf.hasattr("defpoint2") and ent.dxf.hasattr("defpoint3"):
            p2, p3 = ent.dxf.defpoint2, ent.dxf.defpoint3
            p2x, p2y = float(p2.x), float(p2.y)
            p3x, p3y = float(p3.x), float(p3.y)
            if any(sym in cleaned_txt for sym in ("⌀", "∅", "Ø", "ø", "Φ", "φ")):
                mid_x = 0.5 * (p2x + p3x)
                mid_y = 0.5 * (p2y + p3y)
                concentric = [
                    (ch_c, cr_c)
                    for ch_c, cx_c, cy_c, cr_c, is_sc in all_circle_carriers
                    if is_sc and hypot(cx_c - mid_x, cy_c - mid_y) <= concentric_tol_doc
                ]
                if len(concentric) == 1:
                    actual_d = 2.0 * concentric[0][1] * dimlfac
                    tol_c = max(abs_tol_doc * dimlfac, abs(effective_val) * rel_tol)
                    if abs(effective_val - actual_d) > tol_c:
                        findings.append(
                            {
                                "code": "DIAMETER_DIM_CIRCLE_MISMATCH",
                                "handle": handle,
                                "circle_handle": concentric[0][0],
                                "displayed_value": round(effective_val, 6),
                                "actual_circle_diameter": round(actual_d, 6),
                                "delta": round(abs(effective_val - actual_d), 6),
                                "message_zh": (
                                    f"直径标注 #{handle} 显示 {effective_val:g}，但所指圆 #{concentric[0][0]} "
                                    f"真实直径为 {actual_d:.4g}"
                                ),
                            }
                        )
                        continue

            if has_any_model_geometry:
                if dtype == 1:
                    raw_span = hypot(p3x - p2x, p3y - p2y)
                    if raw_span > 1e-9:
                        dux, duy = (p3x - p2x) / raw_span, (p3y - p2y) / raw_span
                    else:
                        dux, duy = 1.0, 0.0
                else:
                    ang_r = radians(float(ent.dxf.get("angle", 0.0)))
                    dux, duy = cos(ang_r), sin(ang_r)
                span_doc = effective_val / max(dimlfac, 1e-9)
                tol_proj = max(abs_tol_doc * 1.5, span_doc * rel_tol)
                p2_has_feat = _has_feature_along_axis(p2x, p2y, dux, duy, tol_proj)
                p3_has_feat = _has_feature_along_axis(p3x, p3y, dux, duy, tol_proj)

                if not p2_has_feat and not p3_has_feat:
                    findings.append(
                        {
                            "code": "ORPHAN_LINEAR_DIMENSION",
                            "handle": handle,
                            "raw_text": raw_text,
                            "measured_geometry_value": round(effective_val, 6),
                            "message_zh": (
                                f"悬空孤儿线性标注 #{handle}（值 {effective_val:g}）两端定义点均无对应几何特征"
                            ),
                        }
                    )
                    continue

                if not p2_has_feat or not p3_has_feat:
                    # Check if the anchored end sits on a parallel geometric edge whose length changed (desynced linear dim)
                    matched_edge_len: float | None = None
                    matched_edge_h: str | None = None
                    anch_x, anch_y = (p2x, p2y) if p2_has_feat else (p3x, p3y)
                    for sax, say, sbx, sby, slen, sh in geom_segments:
                        sux, suy = (sbx - sax) / slen, (sby - say) / slen
                        if abs(sux * duy - suy * dux) > 0.05:
                            continue
                        proj_a = abs((anch_x - sax) * dux + (anch_y - say) * duy)
                        proj_b = abs((anch_x - sbx) * dux + (anch_y - sby) * duy)
                        if min(proj_a, proj_b) <= tol_proj and abs(slen - span_doc) > tol_proj:
                            matched_edge_len = slen
                            matched_edge_h = sh
                            break
                    if matched_edge_len is not None and matched_edge_h is not None:
                        findings.append(
                            {
                                "code": "LINEAR_DIMENSION_GEOMETRY_MISMATCH",
                                "handle": handle,
                                "edge_handle": matched_edge_h,
                                "displayed_value": round(effective_val, 6),
                                "actual_edge_length": round(matched_edge_len * dimlfac, 6),
                                "delta": round(abs(effective_val - matched_edge_len * dimlfac), 6),
                                "message_zh": (
                                    f"线性标注 #{handle} 尺寸为 {effective_val:g}，但所依附几何边 #{matched_edge_h} "
                                    f"真实长度为 {matched_edge_len * dimlfac:.4g}"
                                ),
                            }
                        )
                    else:
                        findings.append(
                            {
                                "code": "ORPHAN_LINEAR_DIMENSION",
                                "handle": handle,
                                "raw_text": raw_text,
                                "measured_geometry_value": round(effective_val, 6),
                                "message_zh": (
                                    f"悬空线性标注 #{handle}（值 {effective_val:g}）其中一端定义点悬空，未对齐任何几何端点或特征"
                                ),
                            }
                        )
                    continue

    # 2. Cross-check MULTILEADER & standalone group TEXT/MTEXT diameter callouts (`⌀20` / `4×⌀14`)
    for ent in alive:
        dt_m = ent.dxftype()
        if dt_m in {"TEXT", "MTEXT"} and solid_circles_list:
            t_raw = str(ent.dxf.get("text", "") or "").strip() if dt_m == "TEXT" else ent.plain_text().strip()
            t_clean = _MTEXT_CTRL_RE.sub("", t_raw).replace("%%c", "⌀").replace("%%C", "⌀")
            m_gt = _GROUP_MULT_DIAM_RE.match(t_clean)
            if m_gt and (m_gt.group("sym") or "").strip() and not re.search(r"\bM\s*\d+", t_clean):
                sym_gt = (m_gt.group("sym") or "").strip()
                is_rad_gt = sym_gt.upper().startswith("R")
                claimed_cnt_t = int(m_gt.group("cnt"))
                val_gt = float(m_gt.group("val"))
                exp_r_gt = (val_gt / doc_dimlfac_default) if is_rad_gt else (val_gt / (2.0 * doc_dimlfac_default))
                anc_t: tuple[float, float] | None = None
                if ent.dxf.hasattr("insert"):
                    ins_p = ent.dxf.insert
                    anc_t = (float(ins_p.x), float(ins_p.y))
                actual_cnt_t = _count_matching_solid_circles_doc(exp_r_gt, anc_t)
                if actual_cnt_t != claimed_cnt_t:
                    findings.append(
                        {
                            "code": "GROUP_CALLOUT_COUNT_MISMATCH",
                            "handle": str(ent.dxf.handle).upper(),
                            "raw_text": t_raw,
                            "claimed_count": claimed_cnt_t,
                            "actual_circle_count": actual_cnt_t,
                            "nominal_diameter": round(2.0 * exp_r_gt * doc_dimlfac_default, 6),
                            "message_zh": (
                                f"文字组标注 #{str(ent.dxf.handle).upper()}「{t_clean}」标称数量为 {claimed_cnt_t}，"
                                f"但图纸同组/同径存活圆孔数量为 {actual_cnt_t}"
                            ),
                        }
                    )
            continue

        if dt_m != "MULTILEADER":
            continue
        txt, landings = _extract_leader_landing_and_text(ent)
        if not txt:
            continue
        txt_norm = txt.replace("%%c", "⌀").replace("%%C", "⌀")
        if solid_circles_list:
            m_gm = _GROUP_MULT_DIAM_RE.match(txt_norm)
            if m_gm and (m_gm.group("sym") or "").strip() and not re.search(r"\bM\s*\d+", txt_norm):
                sym_gm = (m_gm.group("sym") or "").strip()
                is_rad_gm = sym_gm.upper().startswith("R")
                claimed_cnt_m = int(m_gm.group("cnt"))
                val_gm = float(m_gm.group("val"))
                exp_r_gm = (val_gm / doc_dimlfac_default) if is_rad_gm else (val_gm / (2.0 * doc_dimlfac_default))
                anc_m = landings[0] if landings else None
                actual_cnt_m = _count_matching_solid_circles_doc(exp_r_gm, anc_m)
                if actual_cnt_m != claimed_cnt_m:
                    findings.append(
                        {
                            "code": "GROUP_CALLOUT_COUNT_MISMATCH",
                            "handle": str(ent.dxf.handle).upper(),
                            "raw_text": txt,
                            "claimed_count": claimed_cnt_m,
                            "actual_circle_count": actual_cnt_m,
                            "nominal_diameter": round(2.0 * exp_r_gm * doc_dimlfac_default, 6),
                            "message_zh": (
                                f"引线组标注 #{str(ent.dxf.handle).upper()}「{txt_norm}」标称数量为 {claimed_cnt_m}，"
                                f"但图纸同组/同径存活圆孔数量为 {actual_cnt_m}"
                            ),
                        }
                    )

        if not landings:
            continue
        m = _DIAMETER_TOKEN_RE.search(txt)
        if not m:
            continue
        if re.search(r"\bM\s*\d+", txt):
            continue
        claimed_dia = float(m.group("dia"))
        lx, ly = landings[0]
        touched_circles = [
            c
            for c in circles
            if c.dxftype() == "CIRCLE"
            and abs(
                hypot(
                    lx - circle_wcs_map[str(c.dxf.handle).upper()][0],
                    ly - circle_wcs_map[str(c.dxf.handle).upper()][1],
                )
                - float(c.dxf.radius)
            )
            <= landing_tol_doc
        ]
        if touched_circles:
            best_c = min(
                touched_circles,
                key=lambda c: abs(
                    hypot(
                        lx - circle_wcs_map[str(c.dxf.handle).upper()][0],
                        ly - circle_wcs_map[str(c.dxf.handle).upper()][1],
                    )
                    - float(c.dxf.radius)
                ),
            )
            cx0, cy0 = circle_wcs_map[str(best_c.dxf.handle).upper()]
            tol_leader = max(abs_tol_doc, claimed_dia * rel_tol)
            any_matching_concentric = any(
                hypot(
                    circle_wcs_map[str(c.dxf.handle).upper()][0] - cx0,
                    circle_wcs_map[str(c.dxf.handle).upper()][1] - cy0,
                )
                <= neighborhood_tol_doc
                and abs(2.0 * float(c.dxf.radius) - claimed_dia) <= tol_leader
                for c in circles
            )
            actual_dia = 2.0 * float(best_c.dxf.radius)
            if not any_matching_concentric and abs(actual_dia - claimed_dia) > tol_leader:
                findings.append(
                    {
                        "code": "LEADER_CALLOUT_CIRCLE_MISMATCH",
                        "handle": str(ent.dxf.handle).upper(),
                        "circle_handle": str(best_c.dxf.handle).upper(),
                        "displayed_value": round(claimed_dia, 6),
                        "actual_circle_diameter": round(actual_dia, 6),
                        "delta": round(abs(claimed_dia - actual_dia), 6),
                        "message_zh": (
                            f"引线标注 #{str(ent.dxf.handle).upper()} 文字标称 ⌀{claimed_dia:g}，"
                            f"但箭头所指圆孔 #{str(best_c.dxf.handle).upper()} 实际直径为 ⌀{actual_dia:.4g}"
                        ),
                    }
                )

    # 3. Single-drawing HATCH inner hole island vs concentric solid CIRCLE radius check (even without baseline_dxf!)
    if solid_circles_list:
        for ent in alive:
            if ent.dxftype() != "HATCH" or len(ent.paths) < 2:
                continue
            hh = str(ent.dxf.handle).upper()
            ocs = ent.ocs()
            elev_z = float(ent.dxf.elevation.z) if ent.dxf.hasattr("elevation") else 0.0
            try:
                from ezdxf import bbox as _ez_bbox_h

                h_ext = _ez_bbox_h.extents([ent])
                outer_span = (
                    max(float(h_ext.extmax.x) - float(h_ext.extmin.x), float(h_ext.extmax.y) - float(h_ext.extmin.y))
                    if h_ext.has_data
                    else float("inf")
                )
            except Exception:
                outer_span = float("inf")

            island_circles: list[tuple[float, float, float]] = []
            for p_idx, path in enumerate(ent.paths):
                edges = getattr(path, "edges", None)
                if edges is not None:
                    if len(edges) == 1 and getattr(edges[0], "EDGE_TYPE", type(edges[0]).__name__) == "ArcEdge":
                        ae = edges[0]
                        sweep = abs(float(ae.end_angle) - float(ae.start_angle))
                        if sweep >= 359.5 or abs(sweep % 360.0) <= 0.5:
                            ew = ocs.to_wcs((float(ae.center.x), float(ae.center.y), elev_z))
                            ir = float(ae.radius)
                            if 2.0 * ir < outer_span * 0.96 or p_idx > 0:
                                island_circles.append((float(ew.x), float(ew.y), ir))
                else:
                    verts = list(getattr(path, "vertices", ()))
                    is_cl = bool(getattr(path, "is_closed", False))
                    if len(verts) == 2 and is_cl and all(abs(abs(float(v[2])) - 1.0) <= 0.05 for v in verts if len(v) >= 3):
                        mx_i = 0.5 * (float(verts[0][0]) + float(verts[1][0]))
                        my_i = 0.5 * (float(verts[0][1]) + float(verts[1][1]))
                        ir = 0.5 * hypot(float(verts[1][0]) - float(verts[0][0]), float(verts[1][1]) - float(verts[0][1]))
                        ew = ocs.to_wcs((mx_i, my_i, elev_z))
                        if 2.0 * ir < outer_span * 0.96 or p_idx > 0:
                            island_circles.append((float(ew.x), float(ew.y), ir))
                    elif len(verts) >= 8 and is_cl and p_idx > 0:
                        mx_i = sum(float(v[0]) for v in verts) / len(verts)
                        my_i = sum(float(v[1]) for v in verts) / len(verts)
                        dists_i = [hypot(float(v[0]) - mx_i, float(v[1]) - my_i) for v in verts]
                        ir = sum(dists_i) / len(dists_i)
                        if ir > min_rad_doc and max(dists_i) - min(dists_i) <= max(abs_tol_doc, ir * 0.05):
                            ew = ocs.to_wcs((mx_i, my_i, elev_z))
                            island_circles.append((float(ew.x), float(ew.y), ir))

            for icx, icy, ir in island_circles:
                concentric_solid = [
                    (ch_s, cr_s)
                    for ch_s, cx_s, cy_s, cr_s in solid_circles_list
                    if hypot(cx_s - icx, cy_s - icy) <= concentric_tol_doc
                    and 2.0 * cr_s < outer_span * 0.96
                ]
                if not concentric_solid:
                    continue
                tol_hi = max(abs_tol_doc, ir * rel_tol)
                if not any(abs(cr_s - ir) <= tol_hi for _, cr_s in concentric_solid):
                    best_cs = min(concentric_solid, key=lambda item: abs(item[1] - ir))
                    findings.append(
                        {
                            "code": "HATCH_ISLAND_CIRCLE_MISMATCH",
                            "handle": hh,
                            "circle_handle": best_cs[0],
                            "hatch_island_radius": round(ir, 6),
                            "actual_circle_radius": round(best_cs[1], 6),
                            "delta": round(abs(ir - best_cs[1]), 6),
                            "message_zh": (
                                f"剖面填充 #{hh} 内孔岛屿圆弧半径 ({ir:.4g}) 与同心圆孔 #{best_cs[0]} "
                                f"真实半径 ({best_cs[1]:.4g}) 失配"
                            ),
                        }
                    )

    return findings


def _handles_within_box(doc: ezdxf.document.Drawing, box: Sequence[float], pad: float = 1.0) -> set[str]:
    from ezdxf import bbox

    insunits = int(getattr(doc, "units", 0) or 0)
    pad_doc = _mm_to_doc_units(pad, insunits)
    x0, y0, x1, y1 = (
        min(float(box[0]), float(box[2])) - pad_doc,
        min(float(box[1]), float(box[3])) - pad_doc,
        max(float(box[0]), float(box[2])) + pad_doc,
        max(float(box[1]), float(box[3])) + pad_doc,
    )
    allowed: set[str] = set()
    for ent in doc.modelspace():
        if not ent.is_alive:
            continue
        try:
            ext = bbox.extents([ent])
            if ext.has_data:
                if not (ext.extmax.x < x0 or ext.extmin.x > x1 or ext.extmax.y < y0 or ext.extmin.y > y1):
                    allowed.add(str(ent.dxf.handle))
        except Exception:
            continue
    return allowed


def _analyze_documents_batched(
    before_doc: ezdxf.document.Drawing,
    after_doc: ezdxf.document.Drawing,
    *,
    tolerance: float,
) -> dict[str, Any]:
    """Run `analyze_documents`, falling back to per-region batch bounds when >30 changed regions exist."""
    from ezdxf import bbox

    try:
        return analyze_documents(before_doc, after_doc, tolerance=tolerance)
    except RevisionError as exc:
        msg = str(exc)
        if "more than 30 changed regions" not in msg:
            return {
                "status": "blocked",
                "error": msg,
                "issues": [
                    {
                        "code": "local_review_blocked",
                        "handles": [],
                        "location": [0.0, 0.0],
                        "introduced": True,
                        "severity": "error",
                        "message": msg,
                    }
                ],
            }

    insunits = int(getattr(after_doc, "units", 0) or 0)
    pad = max(1e-3, _mm_to_doc_units(5.0, insunits))
    changed = set(
        compare_untouched(
            snapshot_modelspace(before_doc),
            snapshot_modelspace(after_doc),
            set(),
            tolerance,
        )
    )
    raw_boxes: list[list[float]] = []
    for h in sorted(changed):
        for d_cand in (before_doc, after_doc):
            ent = d_cand.entitydb.get(h)
            if ent is None or not ent.is_alive:
                continue
            try:
                ext = bbox.extents([ent], fast=True)
            except Exception:
                continue
            if ext.has_data:
                vals = [float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y)]
                if all(isfinite(v) for v in vals):
                    raw_boxes.append([vals[0] - pad, vals[1] - pad, vals[2] + pad, vals[3] + pad])

    merged_regions: list[list[float]] = []
    for bx in raw_boxes:
        while True:
            hit = next(
                (
                    i
                    for i, old in enumerate(merged_regions)
                    if bx[0] <= old[2] and old[0] <= bx[2] and bx[1] <= old[3] and old[1] <= bx[3]
                ),
                None,
            )
            if hit is None:
                break
            old = merged_regions.pop(hit)
            bx = [min(bx[0], old[0]), min(bx[1], old[1]), max(bx[2], old[2]), max(bx[3], old[3])]
        merged_regions.append(bx)

    dedup_issues: list[dict[str, Any]] = []
    seen_issue_keys: set[tuple[Any, ...]] = set()
    for reg in sorted(merged_regions):
        if reg[2] <= reg[0]:
            reg[2] = reg[0] + pad
        if reg[3] <= reg[1]:
            reg[3] = reg[1] + pad
        try:
            sub_rep = analyze_documents(before_doc, after_doc, bounds=reg, padding=pad, tolerance=tolerance)
        except RevisionError:
            continue
        for iss in sub_rep.get("issues", []):
            loc = tuple(round(float(v), 4) for v in (iss.get("location") or ())[:2])
            ikey = (iss.get("code"), tuple(iss.get("handles") or ()), loc)
            if ikey not in seen_issue_keys:
                seen_issue_keys.add(ikey)
                dedup_issues.append(iss)

    return {
        "schema": "cad-local-review/v1",
        "status": "needs_review" if any(i.get("introduced") for i in dedup_issues) else "checked_with_limits",
        "changed_handles": sorted(changed),
        "regions": sorted(merged_regions),
        "batched_region_count": len(merged_regions),
        "issues": dedup_issues,
    }


def _is_joint_bridged_by_arc(doc: ezdxf.document.Drawing, iss: dict[str, Any], tol: float) -> bool:
    """Return True if an `opened_joint` between two trimmed lines is smoothly bridged by a live ARC."""
    if iss.get("code") != "opened_joint":
        return False
    hs = [str(h) for h in (iss.get("handles") or ())]
    if len(hs) != 2:
        return False
    e1 = doc.entitydb.get(hs[0]) or doc.entitydb.get(hs[0].upper())
    e2 = doc.entitydb.get(hs[1]) or doc.entitydb.get(hs[1].upper())
    if e1 is None or e2 is None or e1.dxftype() != "LINE" or e2.dxftype() != "LINE":
        return False
    pts1 = [(float(e1.dxf.start.x), float(e1.dxf.start.y)), (float(e1.dxf.end.x), float(e1.dxf.end.y))]
    pts2 = [(float(e2.dxf.start.x), float(e2.dxf.start.y)), (float(e2.dxf.end.x), float(e2.dxf.end.y))]
    end_tol = max(tol * 10.0, 1e-3)
    for arc in doc.modelspace().query("ARC"):
        if not arc.is_alive:
            continue
        cx, cy = _circle_wcs_xy(arc)
        r = float(arc.dxf.radius)
        sa = radians(float(arc.dxf.start_angle))
        ea = radians(float(arc.dxf.end_angle))
        a_s = (cx + r * cos(sa), cy + r * sin(sa))
        a_e = (cx + r * cos(ea), cy + r * sin(ea))
        if (
            any(hypot(a_s[0] - p[0], a_s[1] - p[1]) <= end_tol for p in pts1)
            and any(hypot(a_e[0] - q[0], a_e[1] - q[1]) <= end_tol for q in pts2)
        ) or (
            any(hypot(a_e[0] - p[0], a_e[1] - p[1]) <= end_tol for p in pts1)
            and any(hypot(a_s[0] - q[0], a_s[1] - q[1]) <= end_tol for q in pts2)
        ):
            return True
    for ch_line in doc.modelspace().query("LINE"):
        if not ch_line.is_alive or str(ch_line.dxf.handle).upper() in {hs[0].upper(), hs[1].upper()}:
            continue
        cs = (float(ch_line.dxf.start.x), float(ch_line.dxf.start.y))
        ce = (float(ch_line.dxf.end.x), float(ch_line.dxf.end.y))
        if (
            any(hypot(cs[0] - p[0], cs[1] - p[1]) <= end_tol for p in pts1)
            and any(hypot(ce[0] - q[0], ce[1] - q[1]) <= end_tol for q in pts2)
        ) or (
            any(hypot(ce[0] - p[0], ce[1] - p[1]) <= end_tol for p in pts1)
            and any(hypot(cs[0] - q[0], cs[1] - q[1]) <= end_tol for q in pts2)
        ):
            return True
    return False


def _opened_joint_tears_closed_contour(
    before_doc: ezdxf.document.Drawing,
    after_doc: ezdxf.document.Drawing,
    iss: dict[str, Any],
    tol: float,
) -> bool:
    """Return True if an `opened_joint` tore open a closed contour/cycle that existed in `before_doc`."""
    if iss.get("code") != "opened_joint" or not iss.get("introduced", True):
        return False
    if _is_joint_bridged_by_arc(after_doc, iss, tol):
        return False
    hs = [str(h).upper() for h in (iss.get("handles") or ())]
    if not hs:
        return False

    j_tol = max(float(tol) * 10.0, 1e-3)
    clusters: list[tuple[float, float]] = []

    def _vid(px: float, py: float) -> int:
        for idx_c, (cx, cy) in enumerate(clusters):
            if hypot(px - cx, py - cy) <= j_tol:
                return idx_c
        clusters.append((px, py))
        return len(clusters) - 1

    edges: list[tuple[int, int, str]] = []
    skip_lyrs = {"DIM", "CENTER", "HATCH", "TEXT", "FRAME"}
    for ent in before_doc.modelspace():
        if not ent.is_alive:
            continue
        eh = str(ent.dxf.handle).upper()
        if str(ent.dxf.get("layer", "")).upper() in skip_lyrs and eh not in set(hs):
            continue
        dt = ent.dxftype()
        if dt == "LINE":
            u = _vid(float(ent.dxf.start.x), float(ent.dxf.start.y))
            v = _vid(float(ent.dxf.end.x), float(ent.dxf.end.y))
            if u != v:
                edges.append((u, v, eh))
        elif dt == "ARC":
            cx, cy = _circle_wcs_xy(ent)
            r = float(ent.dxf.radius)
            sa = radians(float(ent.dxf.start_angle))
            ea = radians(float(ent.dxf.end_angle))
            u = _vid(cx + r * cos(sa), cy + r * sin(sa))
            v = _vid(cx + r * cos(ea), cy + r * sin(ea))
            if u != v:
                edges.append((u, v, eh))
        elif dt == "LWPOLYLINE":
            if bool(ent.closed) and eh in set(hs):
                return True
            pts_p = [(float(x), float(y)) for x, y in ent.get_points("xy")]
            n_p = len(pts_p)
            for idx_p in range(n_p if ent.closed else max(0, n_p - 1)):
                p1 = pts_p[idx_p]
                p2 = pts_p[(idx_p + 1) % n_p]
                u = _vid(p1[0], p1[1])
                v = _vid(p2[0], p2[1])
                if u != v:
                    edges.append((u, v, eh))

    if len(hs) < 2:
        return False
    h1_edges = [(u, v) for u, v, eh in edges if eh == hs[0]]
    h2_edges = [(u, v) for u, v, eh in edges if eh == hs[1]]
    if not h1_edges or not h2_edges:
        return False

    loc = iss.get("location") or ()
    target_vid: int | None = None
    if len(loc) >= 2:
        lx, ly = float(loc[0]), float(loc[1])
        for idx_c, (cx, cy) in enumerate(clusters):
            if hypot(lx - cx, ly - cy) <= j_tol * 4.0:
                target_vid = idx_c
                break

    for u1, v1 in h1_edges:
        for u2, v2 in h2_edges:
            shared = {u1, v1} & {u2, v2}
            if not shared:
                continue
            for j_v in shared:
                if target_vid is not None and j_v != target_vid:
                    continue
                other1 = v1 if u1 == j_v else u1
                other2 = v2 if u2 == j_v else u2
                if other1 == other2:
                    return True
                adj: dict[int, list[int]] = {}
                for eu, ev, _ in edges:
                    if eu == j_v or ev == j_v:
                        continue
                    adj.setdefault(eu, []).append(ev)
                    adj.setdefault(ev, []).append(eu)
                seen_v = {other1}
                queue_v = [other1]
                while queue_v:
                    cur_v = queue_v.pop()
                    if cur_v == other2:
                        return True
                    for nxt_v in adj.get(cur_v, ()):
                        if nxt_v not in seen_v:
                            seen_v.add(nxt_v)
                            queue_v.append(nxt_v)
    return False


def _render_markdown_summary(report: dict[str, Any]) -> str:
    status_icon = {
        "passed": "PASS",
        "failed": "FAIL",
        "pending_confirmation": "PENDING",
    }
    lines = [
        f"# 统一分级验收报告 (`{report['tier']}` · `{status_icon.get(report['status'], report['status'])}`)",
        "",
        f"- **目标图纸**: `{Path(report['target_dxf']['path']).name}` (`sha256: {report['target_dxf']['sha256'][:16]}...`)",
        f"- **验收档位**: `{'日常改图轻量检查 (light)' if report['tier'] == 'light' else '正式交付全链路核验 (delivery)'}`",
        f"- **综合结论**: `{report['status']}`（通过 {report['summary']['passed_count']} / 失败 {report['summary']['failed_count']} / 待确认 {report['summary']['pending_confirmation_count']}）",
        "",
        "| 检查项 | 档位必选 | 状态 | 结论说明 | 缺少的证据 (`missing_evidence`) |",
        "| :--- | :---: | :---: | :--- | :--- |",
    ]
    for chk in report["checks"]:
        req_str = "是" if chk["required_for_tier"] else ("否" if chk["applicable"] else "不适用")
        miss_str = ", ".join(f"`{m}`" for m in chk["missing_evidence"]) if chk["missing_evidence"] else "—"
        lines.append(
            f"| **{chk['title_zh']}** (`{chk['id']}`) | {req_str} | `{chk['status']}` | {chk['summary_zh']} | {miss_str} |"
        )
    formal = report.get("checks_by_id", {}).get("formal_dwg_pdf_delivery", {})
    delivery = formal.get("evidence", {})
    if formal.get("status") == "passed" and delivery.get("verification_backend") == "opensource_vector_closed_loop":
        controls = delivery["checks"]
        reopened = controls["dwg_reopen_audit"]
        probe = controls["representative_object_editability"].get("probe")
        if probe:
            origin = "复用已验证的转换文件" if reopened.get("conversion_reused") else "本次转换"
            lines.extend(["", "## 开源回读对象检查", "",
                          f"- {origin}，回读 DXF 的 SHA-256 为 `{reopened['readback_dxf_sha256']}`",
                          f"- `{probe['layout']} / {probe['layer']}` 中的 `{probe['entity_type']}`，句柄 `{probe['handle']}`。",
                          "- 在内存中复制并移动该对象，再删除副本。原对象位置保持不变。未操作 CAD 客户端。"])
    project = report.get("checks_by_id", {}).get("project_editability")
    if project:
        evidence = project["evidence"]
        lines.extend(["", "## 项目 DWG 回读", "",
                      f"- 规则 SHA-256 `{evidence['rules_sha256']}`",
                      f"- 转换器 `{evidence.get('readback_driver') or '未执行'}`"])
        for key in ("delivered_dwg_sha256", "readback_dxf_sha256"):
            if key in evidence:
                lines.append(f"- {key} `{evidence[key]}`")
        for layer in evidence.get("observations", {}).get("layers", []):
            lines.append(
                f"- `{layer['layout']} / {layer['layer']}` 实测对象 `{layer['counts']}`，"
                f"ACI {layer['color_aci']}，线宽 {layer['lineweight']}（0.01 mm），"
                f"锁定 {layer['locked']}，可见 {layer['visible']}，打印 {layer['plottable']}"
            )
        for vp in evidence.get("observations", {}).get("viewports", []):
            lines.append(f"- `{vp['layout']} / {vp['layer']}` 视口 {vp['viewport_id']}，"
                         f"比例 {vp['scale']}，锁定 {vp['locked']}")
        if evidence.get("error"):
            lines.append(f"- 异常 `{evidence['error']}`")
        for issue in evidence.get("findings", [])[:30]:
            lines.append(f"- `{json.dumps(issue, ensure_ascii=False)}`")
        if len(evidence.get("findings", [])) > 30:
            lines.append("- 其余违规项及图元句柄见同名 JSON 报告。")
    return "\n".join(lines) + "\n"


def _verify_feature_and_bom_expectations_on_dxf(doc: Any, raw_spec: dict[str, Any]) -> list[str]:
    """Read back compiled feature-graph geometry & assembly BOM rows on the reopened final DXF."""
    mismatches: list[str] = []
    msp = doc.modelspace()
    scale_str = str(((raw_spec.get("sheet") or {}).get("scale")) or "1:1")
    inv_scale = 1.0
    if ":" in scale_str:
        try:
            n_s, d_s = scale_str.split(":", 1)
            inv_scale = float(d_s) / float(n_s)
        except Exception:
            inv_scale = 1.0

    geo_params = ((raw_spec.get("geometry") or {}).get("parameters")) or {}
    feat_exps = list(geo_params.get("feature_expectations") or [])
    if feat_exps:
        w_mm = float(geo_params.get("width_mm") or 0.0)
        h_mm = float(geo_params.get("height_mm") or 0.0)
        t_mm = float(geo_params.get("thickness_mm") or 0.0)
        tol_mm = 0.35

        front_origin: tuple[float, float] | None = None
        cand_boxes: list[tuple[float, float, float, float]] = []
        for poly in msp.query('LWPOLYLINE[layer=="OUTLINE"]'):
            pts = [(float(p[0]), float(p[1])) for p in poly.get_points("xy")]
            if len(pts) >= 3:
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                pw = (max(xs) - min(xs)) * inv_scale
                ph = (max(ys) - min(ys)) * inv_scale
                if abs(pw - w_mm) <= tol_mm and abs(ph - h_mm) <= tol_mm:
                    cand_boxes.append((min(xs), min(ys), max(xs), max(ys)))
        if cand_boxes:
            cand_boxes.sort(key=lambda b: (round(b[0], 2), -round(b[1], 2)))
            front_origin = (cand_boxes[0][0], cand_boxes[0][1])

        outline_circles = [
            (*_circle_wcs_xy(c), float(c.dxf.radius) * 2.0 * inv_scale)
            for c in msp.query('CIRCLE[layer=="OUTLINE"]')
        ]
        outline_arcs = [
            (*_circle_wcs_xy(a), float(a.dxf.radius) * 2.0 * inv_scale)
            for a in msp.query('ARC[layer=="OUTLINE"]')
        ]
        hidden_lens = [
            hypot(float(ln.dxf.end.x) - float(ln.dxf.start.x), float(ln.dxf.end.y) - float(ln.dxf.start.y)) * inv_scale
            for ln in msp.query('LINE[layer=="HIDDEN"]')
        ]

        exp_holes = [e for e in feat_exps if e.get("kind") == "circle_hole"]
        if len(outline_circles) < len(exp_holes):
            mismatches.append(f"circle_hole_count(expected={len(exp_holes)}, actual={len(outline_circles)})")

        for exp in feat_exps:
            ekind = str(exp.get("kind") or "")
            cx_mm, cy_mm = float(exp["center_mm"][0]), float(exp["center_mm"][1])
            if ekind == "circle_hole":
                dia_mm = float(exp["diameter_mm"])
                if front_origin is not None:
                    matched_c = any(
                        hypot((cx_s - front_origin[0]) * inv_scale - cx_mm, (cy_s - front_origin[1]) * inv_scale - cy_mm) <= tol_mm
                        and abs(d_s - dia_mm) <= tol_mm
                        for cx_s, cy_s, d_s in outline_circles
                    )
                else:
                    matched_c = any(abs(d_s - dia_mm) <= tol_mm for _, _, d_s in outline_circles)
                if not matched_c:
                    mismatches.append(f"missing_circle_hole(center=({cx_mm:g},{cy_mm:g}), dia={dia_mm:g}mm)")
                if exp.get("through") is False and exp.get("depth_mm") is not None and hidden_lens:
                    dep_mm = float(exp["depth_mm"])
                    if not any(abs(hl - dep_mm) <= tol_mm for hl in hidden_lens):
                        mismatches.append(f"missing_blind_hole_depth(expected={dep_mm:g}mm, thickness={t_mm:g}mm)")
            elif ekind == "slot_cutout":
                slen_mm = float(exp["length_mm"])
                swid_mm = float(exp["width_mm"])
                cc_dist_mm = slen_mm - swid_mm
                matched_slot = False
                for i_a in range(len(outline_arcs)):
                    ax1, ay1, aw1 = outline_arcs[i_a]
                    if abs(aw1 - swid_mm) > tol_mm:
                        continue
                    for j_a in range(i_a + 1, len(outline_arcs)):
                        ax2, ay2, aw2 = outline_arcs[j_a]
                        if abs(aw2 - swid_mm) > tol_mm:
                            continue
                        pair_span = hypot(ax2 - ax1, ay2 - ay1) * inv_scale
                        if abs(pair_span - cc_dist_mm) <= tol_mm:
                            if front_origin is None:
                                matched_slot = True
                                break
                            mx_mm = (0.5 * (ax1 + ax2) - front_origin[0]) * inv_scale
                            my_mm = (0.5 * (ay1 + ay2) - front_origin[1]) * inv_scale
                            if hypot(mx_mm - cx_mm, my_mm - cy_mm) <= tol_mm:
                                matched_slot = True
                                break
                    if matched_slot:
                        break
                if not matched_slot:
                    mismatches.append(f"missing_slot_cutout(center=({cx_mm:g},{cy_mm:g}), size={slen_mm:g}x{swid_mm:g}mm)")

    parts_list = list(raw_spec.get("parts_list") or [])
    if parts_list:
        row_clusters: list[tuple[float, list[str]]] = []
        for ent in msp:
            if not ent.is_alive or ent.dxftype() != "TEXT":
                continue
            tval = str(ent.dxf.get("text", "")).strip()
            if not tval:
                continue
            ty = float(ent.dxf.insert.y)
            placed = False
            for idx_r, (ry, cells) in enumerate(row_clusters):
                if abs(ty - ry) <= 1.5:
                    cells.append(tval)
                    row_clusters[idx_r] = ((ry + ty) * 0.5, cells)
                    placed = True
                    break
            if not placed:
                row_clusters.append((ty, [tval]))
        for pitem in parts_list:
            iname = str((pitem or {}).get("item") or "").strip()
            iqty = str((pitem or {}).get("quantity") or "").strip()
            if iname and iqty:
                ok_row = any(any(iname in c for c in cells) and iqty in cells for _, cells in row_clusters)
                if not ok_row:
                    mismatches.append(f"bom_row_mismatch(item={iname}, expected_qty={iqty})")

    return mismatches


_AuditSummary = tuple[bool, int, int, float, tuple[LegacyAuditIssue, ...], str, tuple[tuple[str, int], ...]]
_DXF_AUDIT_SUMMARY_CACHE: OrderedDict[tuple[str, int], _AuditSummary] = OrderedDict()
_DXF_AUDIT_SUMMARY_LOCK = threading.Lock()


def _get_cached_dxf_audit_summary(dxf_path: Path, dxf_sha: str, doc: Any) -> _AuditSummary:
    key = (dxf_sha, id(doc))
    with _DXF_AUDIT_SUMMARY_LOCK:
        hit = _DXF_AUDIT_SUMMARY_CACHE.get(key)
        if hit is not None:
            _DXF_AUDIT_SUMMARY_CACHE.move_to_end(key)
    # Uploads also present the complete legacy audit. Share it only within that
    # request; retain just the immutable acceptance fields in the bounded cache.
    memo = _SHARED_LEGACY_AUDIT_CACHE.get()
    if hit is not None and memo is None:
        return hit
    _, leg_key = dxf_file_content_key(dxf_path, digest=dxf_sha)
    legacy = memo.get(leg_key) if memo is not None else None
    if legacy is None:
        kwargs = {"dxf_doc": doc} if "dxf_doc" in inspect.signature(audit_legacy_dxf).parameters else {}
        legacy = audit_legacy_dxf(dxf_path, **kwargs)
        if memo is not None:
            memo[leg_key] = legacy
    if hit is not None:
        return hit
    # ezdxf.audit() repairs the document in place, including undefined styles
    # and layer data. Never let these changes reach the cached source or plot.
    aud = copy.deepcopy(doc).audit()
    issues = tuple(issue for issue in legacy.issues
                   if issue.code in {"TAMPERED_DIMENSION_TEXT", "EXPLODED_DIMENSION_FRAGMENT"})
    # Retain only immutable counts, never an entire drawing's advisory findings.
    counts = tuple(sorted(Counter(issue.code for issue in legacy.issues).items()))
    res = (bool(aud.has_errors), len(aud.errors), len(aud.fixes), legacy.health_score, issues, legacy.status, counts)
    if len(issues) > 256:
        return res
    with _DXF_AUDIT_SUMMARY_LOCK:
        _DXF_AUDIT_SUMMARY_CACHE[key] = res
        while len(_DXF_AUDIT_SUMMARY_CACHE) > 64:
            _DXF_AUDIT_SUMMARY_CACHE.popitem(last=False)
    return res


def _validate_acceptance_outputs(
    report_path: Path | str | None, redline_dxf: Path | str | None, redline_png: Path | str | None,
    *, merkle: bool, inputs: Sequence[Any],
) -> None:
    """Check destinations before conversion or any drawing operation."""
    protected = {Path(p).expanduser().resolve() for p in inputs if isinstance(p, (str, Path))}
    if report_path is not None:
        out = Path(report_path).expanduser()
        if (out.is_symlink() or out.suffix.lower() != ".json"
                or out.name.lower() == "delivery-evidence.json"
                or out.name.lower().endswith(".delivery-evidence.json")):
            raise ValueError("Acceptance output must be a separate JSON report")
        outputs = [out, out.with_suffix(".md")]
        if merkle:
            outputs.append(out.with_name("merkle-delivery-manifest.json"))
        for p in outputs:
            if p.is_symlink() or p.resolve() in protected:
                raise ValueError(f"Acceptance output conflicts with an input or another output: {p.name}")
            protected.add(p.resolve())
    for value, ext in ((redline_dxf, ".dxf"), (redline_png, ".png")):
        if value is None:
            continue
        dest = Path(value).expanduser()
        if (dest.suffix.lower() != ext or dest.is_symlink() or dest.resolve() in protected
                or (ext == ".dxf" and dest.exists())):
            raise ValueError(f"Use a separate, unused {ext} redline destination")


def run_unified_acceptance(
    target_dxf: Path | str,
    *,
    tier: AcceptanceTier = "light",
    baseline_dxf: Path | str | None = None,
    authorized_handles: Sequence[str] | None = None,
    authorized_region_box: Sequence[float] | None = None,
    drawing_set_manifest: Path | str | None = None,
    comment_ledger: dict[str, Any] | Path | str | None = None,
    drawing_spec_path: Path | str | None = None,
    post_conditions: Sequence[PostConditionSpec | dict[str, Any]] = (),
    prior_acceptance_report: Path | str | None = None,
    delivery_evidence_path: Path | str | None = None,
    run_native_delivery: bool | None = None,
    driver_preference: Literal["auto", "autocad", "zwcad", "gstarcad", "opensource"] = "opensource",
    ctb_path: Path | str | None = None,
    plot_layouts: Sequence[str] | Literal["auto", "all"] | None = "auto",
    supersede_stale_acceptance: bool = False,
    require_drawing_set: bool = False,
    require_comment_ledger: bool = False,
    tolerance: float = 1e-4,
    output_report_path: Path | str | None = None,
    delivery_output_dir: Path | str | None = None,
    editability_rules: Path | str | None = None,
    visual_gate: bool = False,
    emit_redline_dxf_path: Path | str | None = None,
    emit_redline_png_path: Path | str | None = None,
    merkle_manifest: bool = False,
) -> dict[str, Any]:
    """Run unified tiered acceptance (`light` or `delivery`) and return a structured report."""
    if tier not in {"light", "delivery"}:
        raise ValueError(f"unsupported acceptance tier: {tier!r}; expected 'light' or 'delivery'")

    dxf_path = Path(target_dxf).expanduser().resolve(strict=True)
    _validate_acceptance_outputs(
        output_report_path, emit_redline_dxf_path, emit_redline_png_path, merkle=merkle_manifest,
        inputs=(dxf_path, baseline_dxf, drawing_set_manifest, comment_ledger, drawing_spec_path,
                prior_acceptance_report, delivery_evidence_path, ctb_path, editability_rules),
    )
    dxf_sha = sha256_file(dxf_path)
    base_dir = dxf_path.parent
    project_rules = None
    if editability_rules is not None:
        if tier != "delivery":
            raise ValueError("--editability-rules requires --tier delivery")
        project_rules, rule_binding = load_project_rules(Path(editability_rules).expanduser().resolve(strict=True))

    doc = read_dxf_readonly_cached(dxf_path, _expected_sha256=dxf_sha)
    requested_layouts = None
    if plot_layouts is not None and plot_layouts != "auto":
        # Validate explicit names even when reusing evidence or running without a driver.
        from cad_skill_core.cad_drivers.vector_pdf_delivery import _resolve_opensource_plot_layouts
        requested_layouts = _resolve_opensource_plot_layouts(dxf_path, plot_layouts, "Model", doc=doc)
        plot_layouts = requested_layouts
    pre_audit_unverified_dims: list[dict[str, Any]] = []
    pre_audit_assoc_mismatches = _cross_check_geometry_associations(
        doc,
        unverified_out=pre_audit_unverified_dims,
        verify_mm_display=tier == "delivery",
    )

    bound_artifacts: dict[str, dict[str, Any]] = {
        "target_dxf": {
            "path": str(dxf_path),
            "sha256": dxf_sha,
            "size": dxf_path.stat().st_size,
        }
    }
    checks: list[dict[str, Any]] = []
    if project_rules is not None:
        bound_artifacts["editability_rules"] = rule_binding

    # -------------------------------------------------------------------------
    # Check 1: Artifact & Review Record Hash Freshness (`artifact_hash_freshness`)
    # -------------------------------------------------------------------------
    stale_records: list[dict[str, Any]] = []
    verified_records: list[str] = []

    rev_report_file = _discover_companion_file(base_dir, ("revision-report.json", "nl-revision-report.json"))
    rev_report_data: dict[str, Any] | None = None
    if rev_report_file is not None:
        try:
            rev_report_data = json.loads(rev_report_file.read_text(encoding="utf-8"))
            bound_artifacts[rev_report_file.name] = {
                "path": str(rev_report_file),
                "sha256": sha256_file(rev_report_file),
            }
            rec_out_sha = rev_report_data.get("output_sha256") or rev_report_data.get("after_sha256")
            rec_out_path = rev_report_data.get("output_path")
            if rec_out_sha and (
                rec_out_path is None or Path(rec_out_path).name == dxf_path.name
            ):
                if str(rec_out_sha).lower() != dxf_sha.lower():
                    stale_records.append(
                        {
                            "record": rev_report_file.name,
                            "code": "STALE_REVISION_REPORT_HASH",
                            "recorded_sha256": rec_out_sha,
                            "current_sha256": dxf_sha,
                        }
                    )
                else:
                    verified_records.append(rev_report_file.name)
            for rel_name, exp_sha in (rev_report_data.get("comment_artifacts") or {}).items():
                art_p = _resolve_contained_secondary_path(
                    rel_name,
                    report_dir=rev_report_file.parent,
                    allow_parent_workspace=False,
                )
                if art_p is None:
                    stale_records.append(
                        {
                            "record": str(rel_name),
                            "code": "UNSAFE_COMMENT_ARTIFACT_PATH",
                            "recorded_sha256": exp_sha,
                            "current_sha256": None,
                        }
                    )
                elif not art_p.is_file() or sha256_file(art_p).lower() != str(exp_sha).lower():
                    stale_records.append(
                        {
                            "record": str(rel_name),
                            "code": "STALE_COMMENT_ARTIFACT_HASH",
                            "recorded_sha256": exp_sha,
                            "current_sha256": sha256_file(art_p) if art_p.is_file() else None,
                        }
                    )
        except Exception as exc:
            stale_records.append({"record": rev_report_file.name, "code": "CORRUPT_REVISION_REPORT", "error": str(exc)})

    comm_report_file = _discover_companion_file(base_dir, ("comment-report.json", "comments/comment-report.json"))
    if comm_report_file is not None:
        try:
            crep = json.loads(comm_report_file.read_text(encoding="utf-8"))
            after_sha = crep.get("after_sha256")
            if after_sha and str(after_sha).lower() != dxf_sha.lower():
                stale_records.append(
                    {
                        "record": str(comm_report_file.relative_to(base_dir)),
                        "code": "STALE_COMMENT_REPORT_HASH",
                        "recorded_sha256": after_sha,
                        "current_sha256": dxf_sha,
                    }
                )
            else:
                verified_records.append(comm_report_file.name)
        except Exception as exc:
            stale_records.append({"record": comm_report_file.name, "code": "CORRUPT_COMMENT_REPORT", "error": str(exc)})

    prior_acc_candidate = (
        Path(prior_acceptance_report).expanduser().resolve(strict=True)
        if prior_acceptance_report is not None
        else _discover_companion_file(base_dir, ("acceptance-report.json",))
    )
    if prior_acc_candidate is not None and not supersede_stale_acceptance:
        fresh_check = verify_acceptance_report_freshness(
            prior_acc_candidate,
            expected_target_dxf=dxf_path,
            expected_editability_rules=editability_rules,
        )
        if not fresh_check["fresh"]:
            stale_records.append(
                {
                    "record": prior_acc_candidate.name,
                    "code": "STALE_ACCEPTANCE_HASH_MISMATCH",
                    "mismatches": fresh_check["mismatches"],
                }
            )
        else:
            verified_records.append(prior_acc_candidate.name)

    companion_ledger_file = _discover_companion_file(
        base_dir, ("comment-ledger.json", f"{dxf_path.stem}.comments.json")
    )
    if companion_ledger_file is not None and comment_ledger is None:
        try:
            raw_led = json.loads(companion_ledger_file.read_text(encoding="utf-8"))
            led_sha = str(raw_led.get("drawing_sha256", "")).lower()
            # If no separate baseline_dxf was supplied, a companion ledger in the same folder must match dxf_sha
            if baseline_dxf is None and led_sha and led_sha != dxf_sha.lower():
                stale_records.append(
                    {
                        "record": companion_ledger_file.name,
                        "code": "STALE_COMMENT_LEDGER_HASH",
                        "recorded_sha256": led_sha,
                        "current_sha256": dxf_sha,
                    }
                )
            else:
                verified_records.append(companion_ledger_file.name)
        except Exception as exc:
            stale_records.append({"record": companion_ledger_file.name, "code": "CORRUPT_COMMENT_LEDGER", "error": str(exc)})

    hash_ok = len(stale_records) == 0
    checks.append(
        {
            "id": "artifact_hash_freshness",
            "title_zh": "审查与验收记录哈希时效核验",
            "category": "provenance_hash",
            "required_for_tier": True,
            "applicable": True,
            "status": "passed" if hash_ok else "failed",
            "summary_zh": (
                f"当前图纸 SHA-256 ({dxf_sha[:12]}...) 与关联审查记录一致（已核对 {len(verified_records)} 份记录）。"
                if hash_ok
                else f"检测到图纸在审查后被改动或沿用过期验收记录（失效记录: {', '.join(r['record'] for r in stale_records)}）！"
            ),
            "evidence": {
                "target_dxf_sha256": dxf_sha,
                "verified_records": verified_records,
                "stale_records": stale_records,
            },
            "missing_evidence": [] if hash_ok else ["fresh_reverified_acceptance_record"],
        }
    )

    # -------------------------------------------------------------------------
    # Check 2: Geometry Structure & Dimension Truth (`geometry_and_dimension_truth`)
    # -------------------------------------------------------------------------
    dxf_has_errors, dxf_error_count, dxf_fix_count, health_score, dimension_issues, legacy_status, legacy_counts = (
        _get_cached_dxf_audit_summary(dxf_path, dxf_sha, doc)
    )
    tampered_issues = [issue.to_dict() for issue in dimension_issues]
    unverified_dims: list[dict[str, Any]] = list(pre_audit_unverified_dims)
    assoc_mismatches = list(pre_audit_assoc_mismatches)

    # Deduplicate by handle + code
    seen_tamper_keys = {(i["code"], tuple(i["handles"])) for i in tampered_issues}
    combined_geom_errors: list[dict[str, Any]] = list(tampered_issues)
    for item in assoc_mismatches:
        key = (item["code"], (item["handle"],))
        if key not in seen_tamper_keys:
            seen_tamper_keys.add(key)
            combined_geom_errors.append(item)

    post_ver_payload: dict[str, Any] | None = None
    post_ver_failed = False
    if post_conditions:
        from pydantic import TypeAdapter

        adapter: TypeAdapter[list[PostConditionSpec]] = TypeAdapter(list[PostConditionSpec])
        parsed_pcs = adapter.validate_python(list(post_conditions))
        ref_base = Path(baseline_dxf).expanduser().resolve(strict=True) if baseline_dxf else dxf_path
        post_ver_payload = verify_revision_post_conditions(ref_base, dxf_path, parsed_pcs)
        post_ver_failed = not bool(post_ver_payload["passed"])

    geom_ok = (
        not dxf_has_errors
        and len(combined_geom_errors) == 0
        and not post_ver_failed
    )
    geom_fail_reasons: list[str] = []
    if dxf_has_errors:
        geom_fail_reasons.append(f"DXF 结构审计错误 {dxf_error_count} 项")
    if combined_geom_errors:
        first_msg = combined_geom_errors[0].get("message_zh", combined_geom_errors[0]["code"])
        geom_fail_reasons.append(f"标注与真实几何不符/炸开标注 {len(combined_geom_errors)} 处（{first_msg}）")
    if post_ver_failed:
        geom_fail_reasons.append("附加后置几何断言未通过")

    if not geom_ok:
        geom_status: CheckStatus = "failed"
        geom_summary = "；".join(geom_fail_reasons)
        geom_missing = ["consistent_dimension_and_geometry"]
    elif unverified_dims:
        geom_status = "pending_confirmation"
        geom_summary = (
            f"检测到 {len(unverified_dims)} 处无法从定义点自动实测的非平凡标注"
            f"（{unverified_dims[0]['message_zh']}），需人工确认真值。"
        )
        geom_missing = ["verifiable_dimension_geometry"]
    else:
        geom_status = "passed"
        geom_summary = (
            f"DXF 重开结构审计 0 错误，检测到的标注与几何一致（健康分 {health_score}/100）。"
        )
        geom_missing = []

    # Open electrical symbols can have intentional gaps. Surface the findings
    # separately from the structural and dimension checks, without auto-repair.
    legacy_issue_counts = dict(legacy_counts)
    if legacy_issue_counts:
        severity = {"critical": "需重点复核", "warning": "有警告", "healthy": "有提示"}[legacy_status]
        details = "、".join(f"{name} × {count}" for name, count in legacy_counts)
        geom_summary += f" 旧图审计{severity}（{details}）。"
        if "UNITLESS_DRAWING" in legacy_issue_counts:
            geom_summary += "图纸未声明单位，导入前请核对比例。"
        if "OPEN_CONTOUR_GAP" in legacy_issue_counts:
            geom_summary += "请按图纸用途复核端点间隙，保留电气符号等有意断开的部位。"

    checks.append(
        {
            "id": "geometry_and_dimension_truth",
            "title_zh": "几何结构与标注真值核验",
            "category": "geometry_truth",
            "required_for_tier": True,
            "applicable": True,
            "status": geom_status,
            "summary_zh": geom_summary,
            "evidence": {
                "dxf_audit_errors": dxf_error_count,
                "dxf_audit_fixes": dxf_fix_count,
                "legacy_health_score": health_score,
                "legacy_audit_status": legacy_status,
                "legacy_issue_counts": legacy_issue_counts,
                "dimension_geometry_mismatches": combined_geom_errors,
                "unverified_dimensions": unverified_dims,
                "post_conditions_result": post_ver_payload,
            },
            "missing_evidence": geom_missing,
        }
    )

    # -------------------------------------------------------------------------
    # Check 3: Modification Scope & Untouched Entities (`modification_scope_untouched`)
    # -------------------------------------------------------------------------
    resolved_baseline: Path | None = None
    inferred_allowed_handles: set[str] | None = (
        {str(h) for h in authorized_handles} if authorized_handles is not None else None
    )
    revision = rev_report_data if isinstance(rev_report_data, dict) else {}
    recorded_source = revision.get("source_path") or revision.get("source_dxf_path")
    baseline_required = rev_report_file is not None or any(
        value is not None for value in (baseline_dxf, authorized_handles, authorized_region_box)
    )
    candidate = None
    unsafe_baseline_path = False
    recorded_sha = revision.get("baseline_sha256") or revision.get("before_sha256")
    if baseline_dxf is not None:
        candidate = Path(baseline_dxf).expanduser().resolve()
    elif recorded_source:
        candidate = _resolve_contained_secondary_path(
            recorded_source,
            report_dir=rev_report_file.parent if rev_report_file is not None else base_dir,
            allow_parent_workspace=True,
        )
        if candidate is None or candidate.suffix.lower() != ".dxf":
            candidate = None
            unsafe_baseline_path = True
    if candidate is not None and candidate.suffix.lower() == ".dxf" and candidate.is_file() and candidate != dxf_path:
        resolved_baseline = candidate

    before_sha = sha256_file(resolved_baseline) if resolved_baseline else None
    if (
        baseline_dxf is None
        and recorded_sha
        and not unsafe_baseline_path
        and (resolved_baseline is None or before_sha != str(recorded_sha).lower())
    ):
        exp_sha_l = str(recorded_sha).lower()
        cp_found: Path | None = None
        for cp_root in (base_dir, base_dir.parent, base_dir.parent.parent):
            cp_dir = cp_root / ".cad-checkpoints"
            if not cp_dir.is_dir():
                continue
            cp_dir_res = cp_dir.resolve()
            idx_file = cp_dir / "checkpoints.json"
            if idx_file.is_file():
                try:
                    idx_data = json.loads(idx_file.read_text(encoding="utf-8"))
                    for item in idx_data.get("checkpoints") or []:
                        if str(item.get("sha256", "")).lower() == exp_sha_l:
                            sp = _resolve_contained_secondary_path(
                                item.get("snapshot_path", ""),
                                report_dir=cp_dir_res,
                                allow_parent_workspace=False,
                            )
                            if sp is None or not sp.is_file():
                                sp = _resolve_contained_secondary_path(
                                    f"snapshots/{item.get('checkpoint_id', '')}.dxf",
                                    report_dir=cp_dir_res,
                                    allow_parent_workspace=False,
                                )
                            if sp is not None and sp.is_file() and sp != dxf_path and sha256_file(sp).lower() == exp_sha_l:
                                cp_found = sp
                                break
                except Exception:
                    pass
            if cp_found is None and (cp_dir / "snapshots").is_dir():
                for sp in sorted((cp_dir / "snapshots").glob("*.dxf")):
                    sp_res = sp.resolve()
                    if sp_res.is_relative_to(cp_dir_res) and sp_res != dxf_path and sha256_file(sp_res).lower() == exp_sha_l:
                        cp_found = sp_res
                        break
            if cp_found is not None:
                resolved_baseline = cp_found
                before_sha = exp_sha_l
                break
    if inferred_allowed_handles is None and authorized_region_box is None:
        pres = revision.get("preservation") or {}
        if "changed_handles" in pres:
            inferred_allowed_handles = {str(h) for h in pres["changed_handles"]}
        elif "touched_handles" in revision:
            inferred_allowed_handles = {
                str(h) for key in ("touched_handles", "created_handles", "deleted_handles")
                for h in (revision.get(key) or [])
            }

    if unsafe_baseline_path:
        checks.append(
            {
                "id": "modification_scope_untouched",
                "title_zh": "局部修改范围与非目标图元保护",
                "category": "scope_isolation",
                "required_for_tier": True,
                "applicable": True,
                "status": "failed",
                "summary_zh": "修订记录中的基线图纸路径越界或包含非法软链跳转，已拦截读取。",
                "evidence": {"recorded_source": recorded_source, "code": "UNSAFE_BASELINE_PATH"},
                "missing_evidence": ["safe_contained_baseline_dxf"],
            }
        )
    elif resolved_baseline is None:
        checks.append(
            {
                "id": "modification_scope_untouched",
                "title_zh": "局部修改范围与非目标图元保护",
                "category": "scope_isolation",
                "required_for_tier": baseline_required,
                "applicable": baseline_required,
                "status": "pending_confirmation" if baseline_required else "passed",
                "summary_zh": (
                    "缺少改图前的独立基线 DXF，无法核对非目标图元。请提供原始基线或对应的检查点副本。"
                    if baseline_required else "当前为独立成图验收，不涉及增量修改范围比对。"
                ),
                "evidence": {"applicable": baseline_required, "expected_baseline_sha256": recorded_sha},
                "missing_evidence": ["baseline_dxf"] if baseline_required else [],
            }
        )
    elif recorded_sha and before_sha != str(recorded_sha).lower():
        checks.append({
            "id": "modification_scope_untouched",
            "title_zh": "局部修改范围与非目标图元保护",
            "category": "scope_isolation",
            "required_for_tier": True,
            "applicable": True,
            "status": "failed",
            "summary_zh": "基线 DXF 的哈希与修订记录不一致，无法验证该次修改。",
            "evidence": {"path": str(resolved_baseline), "expected_baseline_sha256": recorded_sha, "actual_sha256": before_sha},
            "missing_evidence": ["matching_baseline_dxf"],
        })
    else:
        bound_artifacts["baseline_dxf"] = {
            "path": str(resolved_baseline),
            "sha256": before_sha,
            "size": resolved_baseline.stat().st_size,
        }
        before_doc = read_dxf_readonly_cached(resolved_baseline)
        eff_region_box: Sequence[float] | None = authorized_region_box
        if eff_region_box is None and revision.get("enforce_region_box_preservation") and revision.get("region_box"):
            eff_region_box = revision.get("region_box")

        out_box_ok = True
        out_box_violations: list[str] = []
        if eff_region_box is not None:
            from cad_skill_core.revision.post_verify import verify_outside_region_geometry_preserved

            reg_trans_mm = revision.get("region_translate_mm") if isinstance(revision, dict) else None
            out_box_ok, _, out_box_violations = verify_outside_region_geometry_preserved(
                before_doc,
                doc,
                eff_region_box,
                allowed_translate_mm=reg_trans_mm if isinstance(reg_trans_mm, (list, tuple)) else None,
            )

        if eff_region_box is not None:
            from cad_skill_core.revision.post_verify import find_legitimate_group_callout_sync_handles

            if inferred_allowed_handles is None:
                inferred_allowed_handles = _handles_within_box(before_doc, eff_region_box) | _handles_within_box(
                    doc, eff_region_box
                )
            inferred_allowed_handles |= find_legitimate_group_callout_sync_handles(
                before_doc, doc, eff_region_box
            )
            if out_box_ok:
                sb_tmp = snapshot_modelspace(before_doc)
                sa_tmp = snapshot_modelspace(doc)
                sb_ci = {str(k).upper(): v for k, v in sb_tmp.items()}
                sa_ci = {str(k).upper() for k in sa_tmp}
                decomposed_auth_insert = any(
                    (
                        h.upper() in sb_ci
                        and h.upper() not in sa_ci
                        and bool(sb_ci[h.upper()])
                        and sb_ci[h.upper()][0] == [0, "INSERT"]
                    )
                    for h in inferred_allowed_handles
                )
                if authorized_handles is None or decomposed_auth_insert:
                    for ah in set(sa_tmp) - set(sb_tmp):
                        inferred_allowed_handles.add(ah)

        if inferred_allowed_handles is None:
            raw_diff = compare_untouched(
                snapshot_modelspace(before_doc),
                snapshot_modelspace(doc),
                set(),
                tolerance,
            )
            if not raw_diff:
                checks.append(
                    {
                        "id": "modification_scope_untouched",
                        "title_zh": "局部修改范围与非目标图元保护",
                        "category": "scope_isolation",
                        "required_for_tier": True,
                        "applicable": True,
                        "status": "passed",
                        "summary_zh": "与基线图纸完全一致，0 个图元发生变动。",
                        "evidence": {"baseline_sha256": before_sha, "changed_handles": []},
                        "missing_evidence": [],
                    }
                )
            else:
                checks.append(
                    {
                        "id": "modification_scope_untouched",
                        "title_zh": "局部修改范围与非目标图元保护",
                        "category": "scope_isolation",
                        "required_for_tier": True,
                        "applicable": True,
                        "status": "pending_confirmation",
                        "summary_zh": (
                            f"检测到 {len(raw_diff)} 个图元相对基线发生变化，但缺少授权修改范围（authorized_handles 或 revision-plan）以确认是否误伤。"
                        ),
                        "evidence": {"baseline_sha256": before_sha, "unscoped_changes": raw_diff},
                        "missing_evidence": ["authorized_handles_or_revision_plan"],
                    }
                )
        else:
            # Case-insensitive handle matching against ezdxf snapshot keys
            snap_before = snapshot_modelspace(before_doc)
            snap_after = snapshot_modelspace(doc)
            upper_allowed = {h.upper() for h in inferred_allowed_handles}
            exact_allowed = {
                k for k in (set(snap_before) | set(snap_after)) if k.upper() in upper_allowed
            }
            unexpected = compare_untouched(snap_before, snap_after, exact_allowed, tolerance)
            local_rev = _analyze_documents_batched(before_doc, doc, tolerance=tolerance)
            torn_closed_joint_keys: set[int] = set()
            collateral_issues: list[dict[str, Any]] = []
            for idx_iss, iss in enumerate(local_rev.get("issues", [])):
                icode = iss.get("code")
                if icode in {"hatch_boundary_detached", "local_review_blocked"}:
                    collateral_issues.append(iss)
                elif icode == "opened_joint" and _opened_joint_tears_closed_contour(before_doc, doc, iss, tolerance):
                    torn_closed_joint_keys.add(idx_iss)
                    collateral_issues.append(iss)
            joint_warnings = [
                iss
                for idx_iss, iss in enumerate(local_rev.get("issues", []))
                if idx_iss not in torn_closed_joint_keys
                and iss.get("introduced", True)
                and iss.get("code") in {"opened_joint", "removed_connected_edge"}
                and not _is_joint_bridged_by_arc(doc, iss, tolerance)
                and (
                    any(str(h).upper() not in upper_allowed for h in (iss.get("handles") or ()))
                    or iss.get("code") == "opened_joint"
                )
            ]
            scope_hard_ok = len(unexpected) == 0 and len(collateral_issues) == 0 and out_box_ok
            if not scope_hard_ok:
                scope_status: CheckStatus = "failed"
                scope_summary = (
                    f"检测到局部修改误伤非目标图元或闭合轮廓被拉裂：范围外异常变更 {len(unexpected)} 项 "
                    f"({', '.join(('#' + str(u['handle']) + ':' + str(u['change']) if isinstance(u, dict) else '#' + str(u)) for u in unexpected[:6])})"
                    + (
                        f"，选区框外几何丢失/异动 {len(out_box_violations)} 处 ({out_box_violations[:3]})"
                        if out_box_violations
                        else ""
                    )
                    + (
                        f"，伴随闭合轮廓断口/填充脱离/局部审查异常 {len(collateral_issues)} 处"
                        if collateral_issues
                        else ""
                    )
                )
                scope_missing = ["zero_collateral_entity_mutation"]
            elif joint_warnings:
                scope_status = "pending_confirmation"
                scope_summary = (
                    f"检测到局部改图引发连接节点断开或关联边移除误伤告警 {len(joint_warnings)} 处"
                    f"（{', '.join(str(w.get('code')) for w in joint_warnings[:4])}），请确认邻接轮廓完整性。"
                )
                scope_missing = ["confirm_connected_joint_integrity"]
            else:
                scope_status = "passed"
                scope_summary = f"增量范围核验通过：仅授权范围内的图元更新（共 {len(exact_allowed)} 项），范围外图元零误伤。"
                scope_missing = []

            checks.append(
                {
                    "id": "modification_scope_untouched",
                    "title_zh": "局部修改范围与非目标图元保护",
                    "category": "scope_isolation",
                    "required_for_tier": True,
                    "applicable": True,
                    "status": scope_status,
                    "summary_zh": scope_summary,
                    "evidence": {
                        "baseline_sha256": before_sha,
                        "authorized_handles": sorted(upper_allowed),
                        "unexpected_mutations": unexpected,
                        "out_of_box_geometry_violations": out_box_violations,
                        "collateral_review_issues": [*collateral_issues, *joint_warnings],
                        "joint_topology_warnings": joint_warnings,
                        "batched_region_count": local_rev.get("batched_region_count"),
                    },
                    "missing_evidence": scope_missing,
                }
            )

    # -------------------------------------------------------------------------
    # Check 4: Cross-Drawing Physical Measurement (`cross_drawing_set_consistency`)
    # -------------------------------------------------------------------------
    manifest_file = (
        Path(drawing_set_manifest).expanduser().resolve(strict=True)
        if drawing_set_manifest is not None
        else _discover_companion_file(base_dir, ("drawing-set.json",))
    )
    if manifest_file is None:
        checks.append(
            {
                "id": "cross_drawing_set_consistency",
                "title_zh": "跨图配合尺寸物理实测",
                "category": "cross_drawing",
                "required_for_tier": require_drawing_set,
                "applicable": require_drawing_set,
                "status": "pending_confirmation" if require_drawing_set else "passed",
                "summary_zh": (
                    "待补充跨图关联清单 (`cad-drawing-set/v1`) 以核验上下游配合图尺寸。"
                    if require_drawing_set
                    else "单图验收（未配置跨图关联清单 `cad-drawing-set/v1`）。"
                ),
                "evidence": {"applicable": require_drawing_set},
                "missing_evidence": ["drawing_set_manifest"] if require_drawing_set else [],
            }
        )
    else:
        bound_artifacts["drawing_set_manifest"] = {
            "path": str(manifest_file),
            "sha256": sha256_file(manifest_file),
        }
        try:
            ds_res = check_drawing_set(manifest_file)
            ds_ok = ds_res.get("status") == "checked"
            ds_summary = (
                f"跨图几何实测通过：共核验 {len(ds_res.get('parameters', []))} 组关联尺寸参数。"
                if ds_ok
                else (
                    f"跨图配合尺寸不一致或阻断（状态 `{ds_res.get('status')}`："
                    f"阻断 {len(ds_res.get('blockers', []))} 处）！"
                )
            )
        except Exception as exc:
            ds_ok = False
            ds_res = {"status": "invalid_manifest", "error": str(exc)}
            ds_summary = f"跨图关联清单校验失败：{exc}"
        checks.append(
            {
                "id": "cross_drawing_set_consistency",
                "title_zh": "跨图配合尺寸物理实测",
                "category": "cross_drawing",
                "required_for_tier": True,
                "applicable": True,
                "status": "passed" if ds_ok else "failed",
                "summary_zh": ds_summary,
                "evidence": ds_res,
                "missing_evidence": [] if ds_ok else ["synchronized_drawing_set_geometry"],
            }
        )

    # -------------------------------------------------------------------------
    # Check 5: Hash-Bound Comment Ledger (`comment_ledger_verification`)
    # -------------------------------------------------------------------------
    ledger_obj: dict[str, Any] | None = None
    ledger_origin: str | None = None
    ledger_hash_mismatch_msg: str | None = None

    if comment_ledger is not None:
        if isinstance(comment_ledger, (Path, str)):
            lp = Path(comment_ledger).expanduser().resolve(strict=True)
            ledger_origin = str(lp)
            bound_artifacts["comment_ledger"] = {"path": str(lp), "sha256": sha256_file(lp)}
            ledger_obj = json.loads(lp.read_text(encoding="utf-8-sig"))
        else:
            ledger_obj = dict(comment_ledger)
            ledger_origin = "inline_ledger"
    elif companion_ledger_file is not None:
        ledger_origin = str(companion_ledger_file)
        bound_artifacts["comment_ledger"] = {
            "path": str(companion_ledger_file),
            "sha256": sha256_file(companion_ledger_file),
        }
        ledger_obj = json.loads(companion_ledger_file.read_text(encoding="utf-8-sig"))
    else:
        try:
            carried = carried_ledger(dxf_path, dxf_sha, doc)
            if carried is not None:
                ledger_obj = carried
                ledger_origin = "carried_ledger"
        except Exception as exc:
            ledger_hash_mismatch_msg = str(exc)

    if ledger_hash_mismatch_msg is not None:
        checks.append(
            {
                "id": "comment_ledger_verification",
                "title_zh": "哈希绑定审图批注账本核验",
                "category": "comment_ledger",
                "required_for_tier": True,
                "applicable": True,
                "status": "failed",
                "summary_zh": f"批注审查账本已随文件哈希失效：{ledger_hash_mismatch_msg}",
                "evidence": {"error": ledger_hash_mismatch_msg},
                "missing_evidence": ["valid_hash_bound_comment_ledger"],
            }
        )
    elif ledger_obj is None:
        checks.append(
            {
                "id": "comment_ledger_verification",
                "title_zh": "哈希绑定审图批注账本核验",
                "category": "comment_ledger",
                "required_for_tier": require_comment_ledger,
                "applicable": require_comment_ledger,
                "status": "pending_confirmation" if require_comment_ledger else "passed",
                "summary_zh": (
                    "待提供审图批注账本 (`cad-comment-ledger/v1`)。"
                    if require_comment_ledger
                    else "无待核销审图批注账本。"
                ),
                "evidence": {"applicable": require_comment_ledger},
                "missing_evidence": ["comment_ledger"] if require_comment_ledger else [],
            }
        )
    else:
        recorded_led_sha = str(ledger_obj.get("drawing_sha256", "")).lower()
        valid_hashes = {dxf_sha.lower()}
        before_doc_for_ledger: ezdxf.document.Drawing | None = None
        if resolved_baseline is not None:
            valid_hashes.add(sha256_file(resolved_baseline).lower())
            before_doc_for_ledger = read_dxf_readonly_cached(resolved_baseline)

        if recorded_led_sha not in valid_hashes:
            checks.append(
                {
                    "id": "comment_ledger_verification",
                    "title_zh": "哈希绑定审图批注账本核验",
                    "category": "comment_ledger",
                    "required_for_tier": True,
                    "applicable": True,
                    "status": "failed",
                    "summary_zh": (
                        f"批注账本绑定的图纸哈希 ({recorded_led_sha[:12]}...) 与当前图纸 ({dxf_sha[:12]}...) 不匹配，旧审查结论已自动失效！"
                    ),
                    "evidence": {
                        "ledger_origin": ledger_origin,
                        "ledger_drawing_sha256": recorded_led_sha,
                        "current_dxf_sha256": dxf_sha,
                    },
                    "missing_evidence": ["rebased_comment_ledger"],
                }
            )
        else:
            try:
                validate_doc = before_doc_for_ledger if (before_doc_for_ledger is not None and recorded_led_sha != dxf_sha.lower()) else doc
                validate_ledger(ledger_obj, recorded_led_sha, validate_doc)
                led_check = check_ledger(doc, ledger_obj, before=before_doc_for_ledger)
                raw_st = led_check["status"]
                if raw_st == "checks_passed":
                    mapped_st: CheckStatus = "passed"
                    miss_led: list[str] = []
                    msg_led = f"全部有效批注机器核验通过（共 {len(led_check['comments'])} 条）。"
                elif raw_st == "needs_review":
                    mapped_st = "pending_confirmation"
                    miss_led = [
                        f"manual_review:{c['id']}:{m}"
                        for c in led_check["comments"]
                        if c["status"] == "needs_review"
                        for m in (c.get("manual_checks") or ["visual_confirmation"])
                    ]
                    msg_led = f"批注几何断言通过，仍有 {len(miss_led)} 项人工目视检查待确认。"
                else:
                    mapped_st = "failed"
                    failed_ids = [c["id"] for c in led_check["comments"] if c["status"] == "failed"]
                    miss_led = [f"comment_fix:{cid}" for cid in failed_ids]
                    msg_led = f"批注要求未满足：{', '.join(failed_ids)}。"
                checks.append(
                    {
                        "id": "comment_ledger_verification",
                        "title_zh": "哈希绑定审图批注账本核验",
                        "category": "comment_ledger",
                        "required_for_tier": True,
                        "applicable": True,
                        "status": mapped_st,
                        "summary_zh": msg_led,
                        "evidence": {"ledger_origin": ledger_origin, **led_check},
                        "missing_evidence": miss_led,
                    }
                )
            except Exception as exc:
                checks.append(
                    {
                        "id": "comment_ledger_verification",
                        "title_zh": "哈希绑定审图批注账本核验",
                        "category": "comment_ledger",
                        "required_for_tier": True,
                        "applicable": True,
                        "status": "failed",
                        "summary_zh": f"批注账本校验失败：{exc}",
                        "evidence": {"ledger_origin": ledger_origin, "error": str(exc)},
                        "missing_evidence": ["valid_comment_ledger"],
                    }
                )

    # -------------------------------------------------------------------------
    # Check 6: Formal DWG/PDF Delivery Evidence (`formal_dwg_pdf_delivery`)
    # -------------------------------------------------------------------------
    def _discover_matching_delivery_evidence() -> Path | None:
        prefixed = base_dir / f"{dxf_path.stem}.delivery-evidence.json"
        if prefixed.is_file() and not prefixed.is_symlink():
            return prefixed.resolve(strict=True)
        sub_ev = base_dir / f"{dxf_path.stem}_delivery" / "delivery-evidence.json"
        if sub_ev.is_file() and not sub_ev.is_symlink():
            return sub_ev.resolve(strict=True)
        legacy_ev = _discover_companion_file(base_dir, ("delivery-evidence.json",))
        if legacy_ev is not None:
            try:
                raw_leg = json.loads(legacy_ev.read_text(encoding="utf-8"))
                src_entry = (raw_leg.get("bound_files") or {}).get("source_dxf")
                if isinstance(src_entry, dict) and src_entry.get("path"):
                    rec_stem = Path(str(src_entry["path"])).stem.lower()
                    if rec_stem and rec_stem != dxf_path.stem.lower():
                        return None
            except Exception:
                pass
            return legacy_ev
        return None

    existing_deliv = (
        Path(delivery_evidence_path).expanduser().resolve(strict=True)
        if delivery_evidence_path is not None
        else _discover_matching_delivery_evidence()
    )
    should_run_native = bool(run_native_delivery) if run_native_delivery is not None else (tier == "delivery")

    project_check = None

    def check_project_dwg(delivery: dict[str, Any]) -> dict[str, Any]:
        # Reopen a separate DWG copy even when a delivery readback is available.
        # Keep the selected LibreDWG path for both temporary and saved deliveries.
        driver = delivery.get("driver")
        use_libredwg = None
        if isinstance(driver, dict) and driver.get("driver_id") == "libredwg":
            use_libredwg = True
        elif (driver_preference in {"auto", "autocad", "zwcad", "gstarcad"}
              and should_run_native and (existing_deliv is None or run_native_delivery)):
            # Reusing saved evidence alone never authorizes a desktop session.
            use_libredwg = False
        bound = delivery.get("bound_files") or {}
        return project_editability_check(
            project_rules, rule_binding, bound.get("delivered_dwg"), libredwg_only=use_libredwg,
        )

    if existing_deliv is not None and not run_native_delivery:
        allowed_ev_roots: list[Path] = [base_dir, existing_deliv.parent]
        sub_deliv_cand = base_dir / f"{dxf_path.stem}_delivery"
        if sub_deliv_cand.is_dir() and not sub_deliv_cand.is_symlink():
            allowed_ev_roots.append(sub_deliv_cand.resolve())
        # Bind the bytes that were actually checked, even if a companion changes during validation.
        delivery_bytes = existing_deliv.read_bytes()
        try:
            raw_deliv_data = json.loads(delivery_bytes.decode("utf-8-sig"))
        except (ValueError, UnicodeError):
            raw_deliv_data = {}
        if not isinstance(raw_deliv_data, dict):
            raw_deliv_data = {}
        fresh_deliv = verify_delivery_evidence_freshness(
            raw_deliv_data,
            expected_dxf_sha256=dxf_sha,
            allowed_roots=allowed_ev_roots,
        )
        if requested_layouts is not None and requested_layouts != raw_deliv_data.get("plot_layouts"):
            fresh_deliv.update(fresh=False, status="failed", reason="delivery layout selection differs")
            fresh_deliv["mismatches"].append("plot_layouts:request_mismatch")
        if (
            not fresh_deliv["fresh"]
            and supersede_stale_acceptance
            and delivery_evidence_path is None
            and should_run_native
        ):
            # Auto-discovered companion delivery evidence is stale after post-signoff edit;
            # `--supersede-stale` triggers fresh formal delivery regeneration instead of deadlocking.
            existing_deliv = None

    if existing_deliv is not None and not run_native_delivery:
        bound_artifacts["delivery_evidence"] = {
            "path": str(existing_deliv),
            "sha256": hashlib.sha256(delivery_bytes).hexdigest(),
        }
        if not fresh_deliv["fresh"]:
            checks.append(
                {
                    "id": "formal_dwg_pdf_delivery",
                    "title_zh": "正式 DWG/PDF 原生重开、可编辑与多页逐页核验",
                    "category": "native_delivery",
                    "required_for_tier": tier == "delivery",
                    "applicable": True,
                    "status": "failed",
                    "summary_zh": (
                        f"正式交付证据链已随文件改动失效：{', '.join(fresh_deliv['mismatches'])}"
                    ),
                    "evidence": {"freshness": fresh_deliv, "delivery_evidence": raw_deliv_data},
                    "missing_evidence": list(ALL_FORMAL_DELIVERY_CHECKS),
                }
            )
        else:
            deliv_st: CheckStatus = fresh_deliv["status"]
            miss_deliv = list(fresh_deliv["missing_evidence"])
            checks.append(
                {
                    "id": "formal_dwg_pdf_delivery",
                    "title_zh": "正式 DWG/PDF 原生重开、可编辑与多页逐页核验",
                    "category": "native_delivery",
                    "required_for_tier": tier == "delivery",
                    "applicable": True,
                    "status": deliv_st,
                    "summary_zh": (
                        "正式 DWG/PDF 四项交付证据（保存重开、代表性对象可编辑、DXF 回读、多页 PDF 独立重打逐页对比）已全部通过且哈希匹配。"
                        if deliv_st == "passed"
                        else (
                            f"正式交付原生核验待确认（缺少证据: {', '.join(miss_deliv)}）。"
                            if deliv_st == "pending_confirmation"
                            else "正式交付原生核验未通过。"
                        )
                    ),
                    "evidence": raw_deliv_data,
                    "missing_evidence": miss_deliv,
                }
            )
    elif should_run_native:
        explicit_deliv_dir = (
            Path(delivery_output_dir).expanduser().resolve()
            if delivery_output_dir is not None
            else (Path(output_report_path).expanduser().resolve().parent if output_report_path is not None else None)
        )
        if explicit_deliv_dir is not None:
            eff_out_stem: str | None = None
            eff_ev_filename = "delivery-evidence.json"
            existing_shared_ev = explicit_deliv_dir / "delivery-evidence.json"
            collision_detected = False
            if existing_shared_ev.is_file():
                try:
                    prev_ev = json.loads(existing_shared_ev.read_text(encoding="utf-8"))
                    prev_src = ((prev_ev.get("bound_files") or {}).get("source_dxf") or {}).get("path")
                    if isinstance(prev_src, str) and prev_src:
                        if Path(prev_src).expanduser().resolve(strict=False) != dxf_path:
                            collision_detected = True
                except Exception:
                    collision_detected = True
            def occupied(stem: str) -> bool:
                return any(os.path.lexists(explicit_deliv_dir / (stem + suffix)) for suffix in (".dwg", ".pdf"))

            if occupied(dxf_path.stem) or existing_shared_ev.is_symlink():
                collision_detected = True
            if collision_detected:
                src_tag = hashlib.sha256(str(dxf_path).encode("utf-8")).hexdigest()[:8]
                eff_out_stem = f"{dxf_path.stem}-{src_tag}"
                serial = 1
                while occupied(eff_out_stem) or os.path.lexists(explicit_deliv_dir / f"{eff_out_stem}.delivery-evidence.json"):
                    serial += 1
                    eff_out_stem = f"{dxf_path.stem}-{src_tag}-{serial}"
                eff_ev_filename = f"{eff_out_stem}.delivery-evidence.json"

            _deliv_kw: dict[str, Any] = (
                {"dxf_doc": doc} if "dxf_doc" in inspect.signature(run_formal_delivery_verification).parameters else {}
            )
            deliv_rep = run_formal_delivery_verification(
                dxf_path,
                output_dir=explicit_deliv_dir,
                output_stem=eff_out_stem,
                evidence_filename=eff_ev_filename,
                plot_layouts=plot_layouts,
                driver_preference=driver_preference,
                ctb_path=ctb_path,
                **_deliv_kw,
            )
            ev_file = Path(deliv_rep["evidence_path"])
            ev_digest = sha256_file(ev_file)
            companion_prefixed_ev = base_dir / f"{dxf_path.stem}.delivery-evidence.json"
            if (
                supersede_stale_acceptance
                and companion_prefixed_ev.is_file()
                and not companion_prefixed_ev.is_symlink()
                and ev_file.resolve() != companion_prefixed_ev.resolve()
                and os.access(base_dir, os.W_OK)
            ):
                publish_companion_evidence(ev_file, companion_prefixed_ev, ev_digest)
            bound_artifacts["delivery_evidence"] = {
                "path": str(ev_file),
                "sha256": ev_digest,
            }
        else:
            _deliv_kw = (
                {"dxf_doc": doc} if "dxf_doc" in inspect.signature(run_formal_delivery_verification).parameters else {}
            )
            with tempfile.TemporaryDirectory(prefix="cad-acceptance-delivery-") as tmp_deliv_dir:
                deliv_rep = run_formal_delivery_verification(
                    dxf_path,
                    output_dir=Path(tmp_deliv_dir),
                    plot_layouts=plot_layouts,
                    driver_preference=driver_preference,
                    ctb_path=ctb_path,
                    **_deliv_kw,
                )
                if project_rules is not None:
                    project_check = check_project_dwg(deliv_rep)
        deliv_st = deliv_rep["status"]
        miss_deliv = list(deliv_rep.get("missing_evidence") or [])
        checks.append(
            {
                "id": "formal_dwg_pdf_delivery",
                "title_zh": "正式 DWG/PDF 原生重开、可编辑与多页逐页核验",
                "category": "native_delivery",
                "required_for_tier": tier == "delivery",
                "applicable": True,
                "status": deliv_st,
                "summary_zh": (
                    f"已通过 {deliv_rep['driver'].get('product_name')} 完成保存重开、隔离副本可编辑、DXF 回读及 {deliv_rep['bound_files']['delivered_pdf']['page_count']} 页 PDF 独立重打逐页比对。"
                    if deliv_st == "passed"
                    else (
                        f"当前环境未安装原生 CAD 控制台，正式交付证据待确认（缺少: {', '.join(miss_deliv)}）。"
                        if deliv_st == "pending_confirmation"
                        else f"正式 DWG/PDF 原生交付核验失败（未通过项: {', '.join(miss_deliv)}）。"
                    )
                ),
                "evidence": deliv_rep,
                "missing_evidence": miss_deliv,
            }
        )
    else:
        checks.append(
            {
                "id": "formal_dwg_pdf_delivery",
                "title_zh": "正式 DWG/PDF 原生重开、可编辑与多页逐页核验",
                "category": "native_delivery",
                "required_for_tier": tier == "delivery",
                "applicable": True,
                "status": "pending_confirmation",
                "summary_zh": (
                    "正式交付缺少原生 DWG/PDF 核验证据。请提供交付证据报告或运行原生核验。"
                    if tier == "delivery" else "轻量验收尚未执行正式 DWG/PDF 交付核验。"
                ),
                "evidence": {"skipped_in_light_tier": tier == "light"},
                "missing_evidence": list(ALL_FORMAL_DELIVERY_CHECKS),
            }
        )

    # -------------------------------------------------------------------------
    formal = checks[-1]
    evidence = formal["evidence"]
    formal["title_zh"] = "正式 DWG/PDF 重开、可编辑与多页逐页核验"
    if evidence.get("verification_backend") == "opensource_vector_closed_loop":
        formal["summary_zh"] = {
            "passed": "开源转换器完成 DWG 回读和副本编辑探测，PDF 双引擎逐页比对通过。未验证 CAD 客户端交互。",
            "pending_confirmation": "开源 DWG/PDF 交付证据不完整，仍需核验。未验证 CAD 客户端交互。",
            "failed": "开源 DWG/PDF 交付核验失败。未验证 CAD 客户端交互。",
        }[formal["status"]]
        if "readback_entity_copy" in formal["missing_evidence"]:
            formal["summary_zh"] = "旧交付证据缺少回读对象编辑记录，请重新执行开源交付验收。"
    elif formal["status"] == "pending_confirmation" and evidence.get("driver"):
        formal["summary_zh"] = "原生 CAD 交付证据待确认。请检查驱动可用性、签名和核验日志。"
    if "layer_state_check" in formal["missing_evidence"]:
        formal["summary_zh"] = "旧交付证据缺少图层状态比对，请重新执行交付验收。"
    elif "edit_geometry_check" in formal["missing_evidence"]:
        formal["summary_zh"] = "旧交付证据缺少可编辑对象、尺寸或布局比对，请重新执行交付验收。"
    elif "text_style_check" in formal["missing_evidence"]:
        formal["summary_zh"] = "旧交付证据缺少文字样式定义比对，请在新目录重新执行交付验收。"
    if formal["status"] == "failed" and isinstance(evidence.get("checks"), dict):
        equivalence = evidence["checks"].get("dxf_readback_equivalence")
        layer_check = equivalence.get("layer_state_check") if isinstance(equivalence, dict) else None
        changes = layer_check.get("changes") if isinstance(layer_check, dict) else None
        geometry = equivalence.get("edit_geometry_check") if isinstance(equivalence, dict) else None
        styles = geometry.get("text_styles") if isinstance(geometry, dict) else None
        if isinstance(changes, list) and changes:
            names = [str(c.get("layer", "")) for c in changes[:5] if isinstance(c, dict)]
            formal["summary_zh"] = (
                f"DWG 回读发现 {len(changes)} 个图层状态变化（{'、'.join(names)}）。"
                "请核对打印开关、冻结、锁定、颜色、线型和线宽，修复后重新验收。"
            )
        elif isinstance(styles, dict) and styles.get("changes"):
            formal["summary_zh"] = "DWG 回读的文字样式发生变化。请核对字库、大字体、字宽、固定字高、倾角和文字方向。"
        elif isinstance(equivalence, dict) and "ROUNDTRIP_PAPERSPACE_" in str(equivalence.get("summary", "")):
            formal["summary_zh"] = "DWG 回读的布局发生变化。请核对纸张尺寸、方向、打印范围、比例和视口设置。"
        elif isinstance(equivalence, dict) and "ROUNDTRIP_EDIT_GEOMETRY_CHANGED" in str(equivalence.get("summary", "")):
            formal["summary_zh"] = "DWG 回读的可编辑对象与源图不同。请核对单位、几何、原生标注、填充边界及显示属性。"
    if project_rules is not None:
        if project_check is None:
            # Stale external evidence exposes no trusted DWG binding at this level.
            project_check = check_project_dwg(formal["evidence"])
        checks.append(project_check)

    # Check 7: Dimension Provenance & Mating Assumption Confirmation (`dimension_provenance_and_assumptions`)
    # -------------------------------------------------------------------------
    resolved_spec_file: Path | None = None
    if drawing_spec_path is not None:
        resolved_spec_file = Path(drawing_spec_path).expanduser().resolve(strict=True)
    else:
        resolved_spec_file = _discover_companion_file(base_dir, ("drawing-spec.json",))
        if resolved_spec_file is None and base_dir.name == "output":
            for rel_cand in (
                base_dir.parent / "work" / "drawing-spec.json",
                base_dir.parent / "input" / "drawing-spec.json",
            ):
                if rel_cand.is_file():
                    resolved_spec_file = rel_cand.resolve()
                    break

    dimension_provenance_summary: dict[str, Any] | None = None
    if resolved_spec_file is None:
        checks.append(
            {
                "id": "dimension_provenance_and_assumptions",
                "title_zh": "尺寸来源溯源与装配配合尺寸确认",
                "category": "dimension_provenance",
                "required_for_tier": False,
                "applicable": False,
                "status": "passed",
                "summary_zh": "外部或增量改图 DXF（未绑定初始编译规约 drawing-spec.json）。",
                "evidence": {"applicable": False},
                "missing_evidence": [],
            }
        )
    else:
        bound_artifacts["drawing_spec"] = {
            "path": str(resolved_spec_file),
            "sha256": sha256_file(resolved_spec_file),
        }
        try:
            raw_spec = json.loads(resolved_spec_file.read_text(encoding="utf-8"))
            val_blk = raw_spec.get("validation") or {}
            prov_sources = {
                str(p["id"]): p
                for p in (raw_spec.get("provenance") or [])
                if isinstance(p, dict) and p.get("id")
            }
            param_prov = list(val_blk.get("parameter_provenance") or [])
            readiness_val = str(val_blk.get("readiness") or "fit_ready")
            specified_items = [p for p in param_prov if p.get("origin") == "user_specified"]
            derived_items = [p for p in param_prov if p.get("origin") == "derived"]
            mating_assumed_items = [
                p for p in param_prov if p.get("origin") == "system_assumed" and bool(p.get("affects_mating"))
            ]
            non_mating_assumed_items = [
                p for p in param_prov if p.get("origin") == "system_assumed" and not bool(p.get("affects_mating"))
            ]
            broken_links = [
                str(p.get("name"))
                for p in specified_items
                if not p.get("source_id") or str(p["source_id"]) not in prov_sources
            ]
            feature_bom_mismatches = _verify_feature_and_bom_expectations_on_dxf(doc, raw_spec)
            dimension_provenance_summary = {
                "readiness": readiness_val,
                "preflight_message_zh": val_blk.get("preflight_message_zh"),
                "preflight_message_en": val_blk.get("preflight_message_en"),
                "user_specified": specified_items,
                "derived": derived_items,
                "unconfirmed_mating": mating_assumed_items,
                "non_mating_assumed": non_mating_assumed_items,
                "provenance_sources": list(prov_sources.values()),
                "feature_and_bom_mismatches": feature_bom_mismatches,
            }
            if broken_links or feature_bom_mismatches:
                fail_parts: list[str] = []
                if broken_links:
                    fail_parts.append(f"用户指定尺寸缺少可解析的来源记录（source_id 异常：{', '.join(broken_links)}）")
                if feature_bom_mismatches:
                    fail_parts.append(f"图纸特征或明细数量回读与需求预期不一致（{', '.join(feature_bom_mismatches)}）")
                checks.append(
                    {
                        "id": "dimension_provenance_and_assumptions",
                        "title_zh": "尺寸来源溯源与装配配合尺寸确认",
                        "category": "dimension_provenance",
                        "required_for_tier": True,
                        "applicable": True,
                        "status": "failed",
                        "summary_zh": "；".join(fail_parts) + "。",
                        "evidence": {"broken_parameter_links": broken_links, **dimension_provenance_summary},
                        "missing_evidence": (
                            (["valid_dimension_provenance_links"] if broken_links else [])
                            + (["verified_dxf_feature_and_bom_readback"] if feature_bom_mismatches else [])
                        ),
                    }
                )
            elif mating_assumed_items or readiness_val == "schematic_only":
                miss_dims = [f"confirm_mating_dimension:{p['name']}" for p in mating_assumed_items] or [
                    f"confirm_mating_dimension:{k}" for k in (val_blk.get("unconfirmed_mating_params") or ["mating_dimensions"])
                ]
                unconf_desc = "、".join(
                    (
                        f"{p['label_zh']}({p['value']:g}{(' ' + str(p['unit'])).rstrip() if p.get('unit') else ''})"
                        if isinstance(p.get("value"), (int, float))
                        else f"{p['label_zh']}({p.get('value')})"
                    )
                    for p in mating_assumed_items
                )
                checks.append(
                    {
                        "id": "dimension_provenance_and_assumptions",
                        "title_zh": "尺寸来源溯源与装配配合尺寸确认",
                        "category": "dimension_provenance",
                        "required_for_tier": True,
                        "applicable": True,
                        "status": "pending_confirmation",
                        "summary_zh": (
                            f"当前为示意图：{unconf_desc} 来自程序默认公式，尚未确认装配配合尺寸；补齐后即可升级为配合图。"
                            if unconf_desc
                            else "当前为示意图：仍有影响装配配合的默认尺寸待用户确认。"
                        ),
                        "evidence": dimension_provenance_summary,
                        "missing_evidence": miss_dims,
                    }
                )
            else:
                supp_items = [
                    p
                    for p in specified_items
                    if str(p.get("source_file") or "") in {"user-supplement.md", "confirmed-parameters"}
                ]
                supp_note = f"（含补答确认 {len(supp_items)} 项）" if supp_items else ""
                checks.append(
                    {
                        "id": "dimension_provenance_and_assumptions",
                        "title_zh": "尺寸来源溯源与装配配合尺寸确认",
                        "category": "dimension_provenance",
                        "required_for_tier": True,
                        "applicable": True,
                        "status": "passed",
                        "summary_zh": (
                            f"配合图尺寸溯源核验通过：用户指定 {len(specified_items)} 项{supp_note}、"
                            f"由输入公式算得 {len(derived_items)} 项，0 项未确认装配默认尺寸。"
                        ),
                        "evidence": dimension_provenance_summary,
                        "missing_evidence": [],
                    }
                )
        except Exception as exc:
            checks.append(
                {
                    "id": "dimension_provenance_and_assumptions",
                    "title_zh": "尺寸来源溯源与装配配合尺寸确认",
                    "category": "dimension_provenance",
                    "required_for_tier": True,
                    "applicable": True,
                    "status": "failed",
                    "summary_zh": f"编译规约 drawing-spec.json 读取或校验失败：{exc}",
                    "evidence": {"error": str(exc)},
                    "missing_evidence": ["valid_drawing_spec_json"],
                }
            )

    # -------------------------------------------------------------------------
    # Check 8 (Optional): Cross-Discipline Visual Containment & Redline Diagnostic Gate
    # -------------------------------------------------------------------------
    visual_gate_summary: dict[str, Any] | None = None
    if visual_gate or emit_redline_dxf_path is not None or emit_redline_png_path is not None:
        from cad_skill_core.inspection.visual_gate import run_visual_containment_gate

        visual_gate_summary = run_visual_containment_gate(
            dxf_path,
            emit_redline_dxf_path=emit_redline_dxf_path,
            emit_redline_png_path=emit_redline_png_path,
        )
        vg_passed = bool(visual_gate_summary.get("passed"))
        vg_cnt = int(visual_gate_summary.get("violation_count", 0))
        checks.append(
            {
                "id": "visual_containment_gate",
                "title_zh": "跨专业图面越界、标题栏侵入与文字/图块碰撞门禁",
                "category": "visual_containment",
                "required_for_tier": True,
                "applicable": True,
                "status": "passed" if vg_passed else "failed",
                "summary_zh": (
                    "图面已检查区域未检出冲突。"
                    + ("" if visual_gate_summary.get("inner_border_mm") else "未识别内图框，越界未验证。")
                    + ("" if visual_gate_summary.get("titleblock_zone_mm") else "未识别标题栏，侵入未验证。")
                    if vg_passed
                    else f"检出 {vg_cnt} 项图面越界/标题栏侵入/文字或图块碰撞冲突。"
                ),
                "evidence": visual_gate_summary,
                "missing_evidence": [] if vg_passed else ["zero_visual_containment_violations"],
            }
        )

    # -------------------------------------------------------------------------
    # Aggregate Verdict
    # -------------------------------------------------------------------------
    # A successful check must still describe the bytes that will be published.
    # This includes edits made while a converter or the visual gate was running.
    for role in ("target_dxf", "baseline_dxf", "editability_rules", "delivery_evidence"):
        binding = bound_artifacts.get(role)
        if binding and sha256_file(Path(binding["path"])) != binding["sha256"]:
            raise ValueError(f"{role} changed during acceptance; rerun on a stable copy")
    if formal["status"] == "passed" and "delivery_evidence" in bound_artifacts:
        for role in ("delivered_dwg", "delivered_pdf"):
            binding = formal["evidence"]["bound_files"][role]
            if sha256_file(Path(binding["path"])) != binding.get("sha256"):
                raise ValueError(f"{role} changed during acceptance; rerun on a stable copy")
    passed_cnt = sum(1 for c in checks if c["status"] == "passed")
    failed_cnt = sum(1 for c in checks if c["status"] == "failed")
    pending_cnt = sum(1 for c in checks if c["status"] == "pending_confirmation")
    required_pending_cnt = sum(
        1 for c in checks if c["required_for_tier"] and c["status"] == "pending_confirmation"
    )

    if failed_cnt > 0:
        overall_status: CheckStatus = "failed"
    elif required_pending_cnt > 0:
        overall_status = "pending_confirmation"
    else:
        overall_status = "passed"

    all_missing: list[str] = []
    missing_by_check: dict[str, list[str]] = {}
    for chk in checks:
        if chk["missing_evidence"]:
            missing_by_check[chk["id"]] = list(chk["missing_evidence"])
            for item in chk["missing_evidence"]:
                if item not in all_missing:
                    all_missing.append(item)

    report: dict[str, Any] = {
        "schema": UNIFIED_ACCEPTANCE_SCHEMA,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tier": tier,
        "status": overall_status,
        "target_dxf": bound_artifacts["target_dxf"],
        "bound_artifacts": bound_artifacts,
        "summary": {
            "total_checks": len(checks),
            "passed_count": passed_cnt,
            "failed_count": failed_cnt,
            "pending_confirmation_count": pending_cnt,
            "required_pending_count": required_pending_cnt,
            "missing_evidence": all_missing,
            "missing_evidence_by_check": missing_by_check,
        },
        "checks": checks,
        "checks_by_id": {c["id"]: c for c in checks},
    }
    if dimension_provenance_summary is not None:
        report["dimension_provenance"] = dimension_provenance_summary
    if visual_gate_summary is not None:
        report["visual_gate"] = visual_gate_summary
    if merkle_manifest:
        from cad_skill_core.cad_drivers.delivery_evidence import build_merkle_delivery_manifest

        merkle_pdf: Path | None = None
        merkle_dwg: Path | None = None
        deliv_chk_ev = (report["checks_by_id"].get("formal_dwg_pdf_delivery") or {}).get("evidence")
        if isinstance(deliv_chk_ev, dict):
            bf = deliv_chk_ev.get("bound_files")
            if isinstance(bf, dict):
                raw_pdf_info = bf.get("delivered_pdf")
                if isinstance(raw_pdf_info, dict) and raw_pdf_info.get("path"):
                    cpdf = Path(str(raw_pdf_info["path"])).expanduser().resolve(strict=False)
                    if cpdf.is_file():
                        merkle_pdf = cpdf
                raw_dwg_info = bf.get("delivered_dwg")
                if isinstance(raw_dwg_info, dict) and raw_dwg_info.get("path"):
                    cdwg = Path(str(raw_dwg_info["path"])).expanduser().resolve(strict=False)
                    if cdwg.is_file():
                        merkle_dwg = cdwg
        if tier == "light" and merkle_pdf is None and (base_dir / f"{dxf_path.stem}.pdf").is_file():
            merkle_pdf = (base_dir / f"{dxf_path.stem}.pdf").resolve()
        if tier == "light" and merkle_dwg is None and (base_dir / f"{dxf_path.stem}.dwg").is_file():
            merkle_dwg = (base_dir / f"{dxf_path.stem}.dwg").resolve()

        merkle_out_p: Path | None = None
        if output_report_path is not None:
            merkle_out_p = Path(output_report_path).expanduser().resolve().with_name("merkle-delivery-manifest.json")

        cand_dirs = [str(base_dir)]
        if merkle_pdf is not None:
            cand_dirs.append(str(merkle_pdf.parent))
        if merkle_dwg is not None:
            cand_dirs.append(str(merkle_dwg.parent))
        try:
            common_root: Path | None = Path(os.path.commonpath(cand_dirs)).resolve()
        except ValueError:
            common_root = None

        _sys_roots = {
            "/private",
            "/private/tmp",
            "/tmp",
            "/var",
            "/private/var",
            "/Volumes",
        }
        if common_root is None or common_root == Path(common_root.anchor) or str(common_root) in _sys_roots:
            merkle_base = base_dir
            if merkle_pdf is not None and not merkle_pdf.is_relative_to(merkle_base):
                merkle_pdf = None
            if merkle_dwg is not None and not merkle_dwg.is_relative_to(merkle_base):
                merkle_dwg = None
        else:
            merkle_base = common_root

        merkle_dxf_target = dxf_path
        if merkle_out_p is not None:
            out_m_dir = merkle_out_p.parent
            out_m_dir.mkdir(parents=True, exist_ok=True)
            need_stage = False
            try:
                rel_check = Path(os.path.relpath(merkle_base, out_m_dir.resolve())).as_posix()
                rel_parts = [pt for pt in rel_check.split("/") if pt not in ("", ".")]
                up_n = 0
                while up_n < len(rel_parts) and rel_parts[up_n] == "..":
                    up_n += 1
                if up_n > 3 or ".." in rel_parts[up_n:]:
                    need_stage = True
                else:
                    probe_cur = out_m_dir.resolve()
                    for _ in range(up_n):
                        probe_cur = probe_cur.parent
                        if probe_cur == Path(probe_cur.anchor) or str(probe_cur) in _sys_roots:
                            need_stage = True
                            break
            except Exception:
                need_stage = True

            if need_stage:
                stage_dir = Path(tempfile.mkdtemp(prefix="_merkle_inputs-", dir=out_m_dir))
                staged_dxf = stage_dir / dxf_path.name
                if dxf_path.resolve() != staged_dxf.resolve():
                    shutil.copy2(dxf_path, staged_dxf)
                merkle_dxf_target = staged_dxf
                if merkle_pdf is not None and merkle_pdf.is_file():
                    staged_pdf = stage_dir / merkle_pdf.name
                    if merkle_pdf.resolve() != staged_pdf.resolve():
                        shutil.copy2(merkle_pdf, staged_pdf)
                    merkle_pdf = staged_pdf
                if merkle_dwg is not None and merkle_dwg.is_file():
                    staged_dwg = stage_dir / merkle_dwg.name
                    if merkle_dwg.resolve() != staged_dwg.resolve():
                        shutil.copy2(merkle_dwg, staged_dwg)
                    merkle_dwg = staged_dwg
                merkle_base = out_m_dir.resolve()

        _mk_kw: dict[str, Any] = (
            {"dxf_doc": doc}
            if merkle_dxf_target.resolve() == dxf_path.resolve()
            and "dxf_doc" in inspect.signature(build_merkle_delivery_manifest).parameters
            else {}
        )
        merkle_obj = build_merkle_delivery_manifest(
            merkle_dxf_target,
            pdf_path=merkle_pdf,
            dwg_path=merkle_dwg,
            audit_report={
                "schema": UNIFIED_ACCEPTANCE_SCHEMA,
                "tier": tier,
                "status": overall_status,
                "target_dxf_sha256": dxf_sha,
                **({"editability_rules_sha256": rule_binding["sha256"],
                    "project_editability": project_check["status"]} if project_rules is not None else {}),
            },
            base_dir=merkle_base,
            output_manifest_path=merkle_out_p,
            **_mk_kw,
        )
        if merkle_out_p is not None and merkle_out_p.is_file():
            merkle_obj["manifest_path"] = str(merkle_out_p)
            report["merkle_manifest_path"] = str(merkle_out_p)
        merkle_obj["base_dir"] = str(merkle_base)
        report["merkle_manifest"] = merkle_obj
    report["markdown_summary"] = _render_markdown_summary(report)

    if output_report_path is not None:
        out_p = Path(output_report_path).expanduser().resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        md_p = out_p.with_suffix(".md")
        for dest_f, content_str in (
            (out_p, json.dumps(report, ensure_ascii=False, indent=2)),
            (md_p, report["markdown_summary"]),
        ):
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=dest_f.parent,
                prefix=f".{dest_f.stem}-",
                suffix=dest_f.suffix or ".tmp",
                delete=False,
            ) as tf:
                tmp_f = Path(tf.name)
                tf.write(content_str)
            try:
                os.replace(tmp_f, dest_f)
            except Exception:
                tmp_f.unlink(missing_ok=True)
                raise
        report["report_path"] = str(out_p)
        report["markdown_path"] = str(md_p)

    return report


_ALLOWED_ACCEPTANCE_DXF_ROLES = frozenset({"target_dxf", "baseline_dxf"})
_ALLOWED_ACCEPTANCE_JSON_ROLES = frozenset(
    {
        "editability_rules",
        "delivery_evidence",
        "revision_report",
        "revision-report.json",
        "nl-revision-report.json",
        "comment_ledger",
        "comment_report",
        "drawing_set_manifest",
        "drawing_spec",
        "prior_acceptance_report",
    }
)


def _same_json_evidence(left: Any, right: Any) -> bool:
    # In Python, 1 == True. A numeric flag is not a verified Boolean result.
    try:
        return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(right, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError):
        return False


def verify_acceptance_report_freshness(
    report_or_path: dict[str, Any] | Path | str,
    *,
    expected_target_dxf: Path | str | None = None,
    expected_editability_rules: Path | str | None = None,
) -> dict[str, Any]:
    """Verify that every artifact bound in `acceptance-report.json` still has its exact SHA-256."""
    rp: Path | None = None
    if isinstance(report_or_path, (Path, str)):
        rp = Path(report_or_path).expanduser().resolve(strict=True)
        try:
            payload = json.loads(rp.read_text(encoding="utf-8-sig"))
        except ValueError:
            return {"fresh": False, "mismatches": ["invalid_json"]}
    else:
        payload = dict(report_or_path)

    if not isinstance(payload, dict):
        return {"fresh": False, "mismatches": ["invalid_report"]}
    if payload.get("schema") != UNIFIED_ACCEPTANCE_SCHEMA:
        return {
            "fresh": False,
            "mismatches": [f"invalid_schema:{payload.get('schema')}"],
        }

    exp_p: Path | None = (
        Path(expected_target_dxf).expanduser().resolve(strict=True)
        if expected_target_dxf is not None
        else None
    )
    anchor_dir: Path | None = (
        rp.parent
        if rp is not None
        else (exp_p.parent if exp_p is not None else None)
    )
    extra_roots: list[Path] = [exp_p.parent] if exp_p is not None else []

    mismatches: list[str] = []
    bound = payload.get("bound_artifacts") or {}
    if not bound and "target_dxf" in payload:
        bound = {"target_dxf": payload["target_dxf"]}
    if not isinstance(bound, dict) or "target_dxf" not in bound:
        return {"fresh": False, "mismatches": ["target_dxf:missing_binding"]}
    verified: dict[str, Path] = {}
    explicit_rules = (
        Path(expected_editability_rules).expanduser().resolve()
        if expected_editability_rules is not None else None
    )
    indexed = payload.get("checks_by_id")
    project = indexed.get("project_editability") if isinstance(indexed, dict) else None
    checks = payload.get("checks")
    rows = [c for c in checks if isinstance(c, dict) and c.get("id") == "project_editability"] if isinstance(checks, list) else []
    if explicit_rules is not None or rows or project is not None or "editability_rules" in bound:
        if "editability_rules" not in bound:
            mismatches.append("editability_rules:missing_binding")
        if (not isinstance(project, dict) or not _same_json_evidence(rows, [project]) or payload.get("tier") != "delivery"
                or project.get("status") not in ("passed", "failed", "pending_confirmation")
                or (payload.get("status") == "passed" and project.get("status") != "passed")):
            mismatches.append("project_editability:invalid_check")

    expected_target_sha: str | None = sha256_file(exp_p) if exp_p is not None else None

    for role, info in bound.items():
        if (not isinstance(info, dict) or not isinstance(info.get("path"), str)
                or not isinstance(info.get("sha256"), str) or not info["sha256"]):
            mismatches.append(f"{role}:invalid_binding")
            continue
        role_str = str(role)
        if role_str in _ALLOWED_ACCEPTANCE_DXF_ROLES:
            required_ext = ".dxf"
        elif role_str in _ALLOWED_ACCEPTANCE_JSON_ROLES:
            required_ext = ".json"
        else:
            mismatches.append(f"{role_str}:unsafe_path")
            continue

        if anchor_dir is None:
            # Refuse to read arbitrary host paths from unanchored dict payloads
            mismatches.append(f"{role_str}:unsafe_path")
            continue

        raw_p_str = info["path"]
        role_extra_roots: list[Path] = list(extra_roots)
        if role_str == "editability_rules" and explicit_rules is not None:
            role_extra_roots.append(explicit_rules.parent)
        if (
            required_ext == ".json"
            and role_str == "drawing_spec"
            and anchor_dir.name in {"output", "revised", "work"}
            and Path(str(raw_p_str)).name == "drawing-spec.json"
        ):
            for sub_n in ("work", "input"):
                cand_sub = anchor_dir.parent / sub_n
                if cand_sub.is_dir():
                    role_extra_roots.append(cand_sub.resolve())
        p = _resolve_contained_secondary_path(
            raw_p_str,
            report_dir=anchor_dir,
            allow_parent_workspace=(required_ext == ".dxf"),
            extra_roots=role_extra_roots,
        )
        if p is None or p.suffix.lower() != required_ext:
            mismatches.append(f"{role_str}:unsafe_path")
            continue
        if role_str == "editability_rules" and explicit_rules is not None and p != explicit_rules:
            mismatches.append("editability_rules:unexpected_path")
            continue

        if not p.is_file():
            mismatches.append(f"{role_str}:missing_file:{p.name}")
            continue
        cur_sha = sha256_file(p)
        if cur_sha.lower() != str(info["sha256"]).lower():
            mismatches.append(f"{role_str}:sha256_changed")
            continue
        verified[role_str] = p

    # A matching JSON file alone cannot attest to its DWG or PDF. Verify a
    # passing delivery even for projects without additional layer rules.
    formal = indexed.get("formal_dwg_pdf_delivery") if isinstance(indexed, dict) else None
    formal_passed = isinstance(formal, dict) and formal.get("status") == "passed"
    project_passed = isinstance(project, dict) and project.get("status") == "passed"
    delivery: dict[str, Any] = {}
    if formal_passed or project_passed or (payload.get("tier") == "delivery" and payload.get("status") == "passed"):
        rows = payload.get("checks")
        formal_rows = [c for c in rows if isinstance(c, dict) and c.get("id") == "formal_dwg_pdf_delivery"] if isinstance(rows, list) else []
        if (not isinstance(formal, dict) or not _same_json_evidence(formal_rows, [formal])
                or (payload.get("status") == "passed" and not formal_passed)):
            mismatches.append("formal_dwg_pdf_delivery:invalid_check")
        ev_path = verified.get("delivery_evidence")
        if ev_path is None or "target_dxf" not in verified:
            mismatches.append("formal_dwg_pdf_delivery:missing_delivery_binding")
        else:
            try:
                raw = ev_path.read_bytes()
                if hashlib.sha256(raw).hexdigest() != bound["delivery_evidence"]["sha256"]:
                    raise ValueError("changed delivery evidence")
                parsed = json.loads(raw.decode("utf-8-sig"))
                if not isinstance(parsed, dict):
                    raise ValueError("invalid delivery evidence")
                delivery = parsed
                state = verify_delivery_evidence_freshness(
                    delivery, expected_dxf_sha256=bound["target_dxf"]["sha256"],
                    allowed_roots=[ev_path.parent, verified["target_dxf"].parent],
                )
                mismatches.extend(f"delivery_evidence:{m}" for m in state["mismatches"])
                if formal_passed:
                    if state["status"] != "passed":
                        mismatches.append("formal_dwg_pdf_delivery:unverified_result")
                    embedded = formal.get("evidence")
                    if not isinstance(embedded, dict) or any(
                        not _same_json_evidence(embedded.get(k), delivery.get(k))
                        for k in ("status", "plot_layouts", "verification_backend", "source_dxf_sha256",
                                  "bound_files", "driver", "checks")
                    ):
                        mismatches.append("formal_dwg_pdf_delivery:evidence_mismatch")
            except (OSError, TypeError, ValueError):
                mismatches.append("formal_dwg_pdf_delivery:invalid_delivery_evidence")

    if isinstance(project, dict) and "editability_rules" in verified:
        evidence = project.get("evidence")
        if (not isinstance(evidence, dict)
                or evidence.get("rules_sha256") != bound["editability_rules"]["sha256"]):
            mismatches.append("project_editability:rules_sha256_mismatch")
        elif project_passed:
            driver = evidence.get("readback_driver")
            digest = evidence.get("readback_dxf_sha256")
            observations = evidence.get("observations")
            # Older reports have no driver constraint. New pinned reports must
            # agree with both the actual reader and the bound delivery driver.
            delivery_driver = delivery.get("driver")
            wrong_driver = "required_readback_driver" in evidence and (
                evidence["required_readback_driver"] != "libredwg" or driver != "libredwg"
                or not isinstance(delivery_driver, dict) or delivery_driver.get("driver_id") != "libredwg"
            )
            if (wrong_driver or not isinstance(driver, str) or driver.strip().lower() in ("", "dxf-passthrough")
                    or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest)
                    or evidence.get("findings") != [] or project.get("missing_evidence") != []
                    or not isinstance(observations, dict)
                    or not all(isinstance(observations.get(k), list) for k in ("layers", "viewports"))):
                mismatches.append("project_editability:invalid_readback_result")
            files = delivery.get("bound_files")
            dwg = files.get("delivered_dwg") if isinstance(files, dict) else None
            if (not isinstance(dwg, dict) or not dwg.get("sha256")
                    or dwg["sha256"] != evidence.get("delivered_dwg_sha256")):
                mismatches.append("project_editability:delivered_dwg_mismatch")

    if exp_p is not None:
        assert expected_target_sha is not None
        target_info = payload.get("target_dxf") or bound.get("target_dxf")
        rec_target_sha = str(target_info.get("sha256", "") if isinstance(target_info, dict) else "").lower()
        if not rec_target_sha or rec_target_sha != expected_target_sha.lower():
            if "target_dxf:sha256_changed" not in mismatches:
                mismatches.append("target_dxf:sha256_changed")

    return {
        "fresh": len(mismatches) == 0,
        "recorded_status": payload.get("status"),
        "recorded_tier": payload.get("tier"),
        "mismatches": mismatches,
    }
