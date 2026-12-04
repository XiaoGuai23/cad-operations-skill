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

from collections.abc import Sequence
from datetime import datetime, timezone
import json
from math import cos, hypot, isfinite, radians, sin
import os
from pathlib import Path, PureWindowsPath
import re
import tempfile
from typing import Any, Literal

import ezdxf

from cad_skill_core.cad_drivers.delivery_evidence import (
    ALL_FORMAL_DELIVERY_CHECKS,
    run_formal_delivery_verification,
    verify_delivery_evidence_freshness,
)
from cad_skill_core.inspection.legacy_audit import (
    _MTEXT_CTRL_RE,
    _mm_to_doc_units,
    _parse_displayed_nominal,
    audit_legacy_dxf,
)
from cad_skill_core.revision.common import (
    RevisionError,
    compare_untouched,
    sha256_file,
    snapshot_modelspace,
)
from cad_skill_core.revision.drawing_set import check_drawing_set, measure_feature
from cad_skill_core.revision.ledger import carried_ledger, check_ledger, validate_ledger
from cad_skill_core.revision.local_review import analyze_documents
from cad_skill_core.revision.post_verify import (
    PostConditionSpec,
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


def _cross_check_geometry_associations(
    doc: ezdxf.document.Drawing,
    *,
    abs_tol: float = 0.2,
    rel_tol: float = 0.02,
    unverified_out: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Verify native DIMENSIONs and diameter callouts against actual modelspace geometry."""
    insunits = int(getattr(doc, "units", 0) or 0)
    abs_tol_doc = _mm_to_doc_units(abs_tol, insunits)
    concentric_tol_doc = _mm_to_doc_units(1.0, insunits)
    landing_tol_doc = _mm_to_doc_units(0.6, insunits)
    neighborhood_tol_doc = _mm_to_doc_units(1.5, insunits)
    min_rad_doc = min(1e-6, _mm_to_doc_units(1e-4, insunits))

    msp = doc.modelspace()
    alive = [e for e in msp if e.is_alive]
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
    findings: list[dict[str, Any]] = []

    # 1. Cross-check every DIMENSION entity's displayed text vs true defpoint measurement
    #    AND vs concentric/touched CIRCLE geometry when displaying a diameter/radius!
    for ent in alive:
        if ent.dxftype() != "DIMENSION":
            continue
        handle = str(ent.dxf.handle).upper()
        raw_text = str(ent.dxf.get("text", "") or "")
        dtype = int(ent.dxf.get("dimtype", 0)) & 7

        dimlfac = 1.0
        if dtype not in {2, 5}:
            try:
                ovr_dstyle = ent.get_acad_dstyle(doc) if hasattr(ent, "get_acad_dstyle") else {}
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

        true_def_val: float | None = None
        try:
            true_def_val = float(measure_feature(doc, {"handle": handle}, "dimension")) * dimlfac
        except Exception:
            true_def_val = _measure_dimension_wcs_fallback(ent, dimlfac)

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
        if displayed_val is None or is_thread:
            continue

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

        # Also check if a linear/diameter DIMENSION claiming `⌀D` spans a concentric CIRCLE whose actual diameter != D!
        cleaned_txt = _MTEXT_CTRL_RE.sub("", raw_text).replace("%%c", "⌀").replace("%%C", "⌀")
        if any(sym in cleaned_txt for sym in ("⌀", "∅", "Ø", "ø", "Φ", "φ")):
            if ent.dxf.hasattr("defpoint2") and ent.dxf.hasattr("defpoint3"):
                p2, p3 = ent.dxf.defpoint2, ent.dxf.defpoint3
                mid_x = 0.5 * (float(p2.x) + float(p3.x))
                mid_y = 0.5 * (float(p2.y) + float(p3.y))
                concentric = [
                    c
                    for c in circles
                    if c.dxftype() == "CIRCLE"
                    and hypot(
                        circle_wcs_map[str(c.dxf.handle).upper()][0] - mid_x,
                        circle_wcs_map[str(c.dxf.handle).upper()][1] - mid_y,
                    )
                    <= concentric_tol_doc
                ]
                if len(concentric) == 1:
                    actual_d = 2.0 * float(concentric[0].dxf.radius) * dimlfac
                    tol = max(abs_tol_doc * dimlfac, abs(displayed_val) * rel_tol)
                    if abs(displayed_val - actual_d) > tol:
                        findings.append(
                            {
                                "code": "DIAMETER_DIM_CIRCLE_MISMATCH",
                                "handle": handle,
                                "circle_handle": str(concentric[0].dxf.handle).upper(),
                                "displayed_value": round(displayed_val, 6),
                                "actual_circle_diameter": round(actual_d, 6),
                                "delta": round(abs(displayed_val - actual_d), 6),
                                "message_zh": (
                                    f"直径标注 #{handle} 显示 {displayed_val:g}，但所指圆 #{str(concentric[0].dxf.handle).upper()} "
                                    f"真实直径为 {actual_d:.4g}"
                                ),
                            }
                        )

    # 2. Cross-check MULTILEADER diameter callouts (`⌀20` / `4×⌀14`) whose arrowhead lands on a CIRCLE perimeter
    for ent in alive:
        if ent.dxftype() != "MULTILEADER":
            continue
        txt, landings = _extract_leader_landing_and_text(ent)
        if not txt or not landings:
            continue
        m = _DIAMETER_TOKEN_RE.search(txt)
        if not m:
            continue
        # Skip thread callouts like M12 or composite counterbore strings with depth symbols unless plain diameter
        if re.search(r"\bM\s*\d+", txt):
            continue
        claimed_dia = float(m.group("dia"))
        lx, ly = landings[0]
        # Find circle whose perimeter passes right through the leader landing point (within 0.6 mm scaled to doc units)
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
            # Only flag if there is NO circle in the neighborhood matching claimed_dia (avoids concentric boss/hole false positives)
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
        req_str = "是" if chk["required_for_tier"] else "否(正式交付必选)"
        miss_str = ", ".join(f"`{m}`" for m in chk["missing_evidence"]) if chk["missing_evidence"] else "—"
        lines.append(
            f"| **{chk['title_zh']}** (`{chk['id']}`) | {req_str} | `{chk['status']}` | {chk['summary_zh']} | {miss_str} |"
        )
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
    driver_preference: Literal["auto", "autocad", "zwcad", "gstarcad", "opensource"] = "autocad",
    ctb_path: Path | str | None = None,
    plot_layouts: Sequence[str] | Literal["auto", "all"] | None = "auto",
    supersede_stale_acceptance: bool = False,
    require_drawing_set: bool = False,
    require_comment_ledger: bool = False,
    tolerance: float = 1e-4,
    output_report_path: Path | str | None = None,
    delivery_output_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Run unified tiered acceptance (`light` or `delivery`) and return a structured report."""
    if tier not in {"light", "delivery"}:
        raise ValueError(f"unsupported acceptance tier: {tier!r}; expected 'light' or 'delivery'")

    dxf_path = Path(target_dxf).expanduser().resolve(strict=True)
    dxf_sha = sha256_file(dxf_path)
    base_dir = dxf_path.parent

    doc = ezdxf.readfile(dxf_path)
    pre_audit_unverified_dims: list[dict[str, Any]] = []
    pre_audit_assoc_mismatches = _cross_check_geometry_associations(
        doc,
        unverified_out=pre_audit_unverified_dims,
    )
    dxf_audit = doc.audit()

    bound_artifacts: dict[str, dict[str, Any]] = {
        "target_dxf": {
            "path": str(dxf_path),
            "sha256": dxf_sha,
            "size": dxf_path.stat().st_size,
        }
    }
    checks: list[dict[str, Any]] = []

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
    legacy_rep = audit_legacy_dxf(dxf_path)
    tampered_issues = [
        i.to_dict()
        for i in legacy_rep.issues
        if i.code in {"TAMPERED_DIMENSION_TEXT", "EXPLODED_DIMENSION_FRAGMENT"}
    ]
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
        not dxf_audit.has_errors
        and len(combined_geom_errors) == 0
        and not post_ver_failed
    )
    geom_fail_reasons: list[str] = []
    if dxf_audit.has_errors:
        geom_fail_reasons.append(f"DXF 结构审计错误 {len(dxf_audit.errors)} 项")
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
            f"DXF 重开审计 0 错误，标注文字与真实定义点/关联圆孔几何尺寸一致（健康分 {legacy_rep.health_score}/100）。"
        )
        geom_missing = []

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
                "dxf_audit_errors": len(dxf_audit.errors),
                "dxf_audit_fixes": len(dxf_audit.fixes),
                "legacy_health_score": legacy_rep.health_score,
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
        if candidate is None:
            unsafe_baseline_path = True
    if candidate is not None and candidate.is_file() and candidate != dxf_path:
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
        before_doc = ezdxf.readfile(resolved_baseline)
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
            if inferred_allowed_handles is None:
                inferred_allowed_handles = _handles_within_box(before_doc, eff_region_box) | _handles_within_box(
                    doc, eff_region_box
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
            collateral_issues = [
                iss
                for iss in local_rev.get("issues", [])
                if iss.get("code") in {"hatch_boundary_detached", "local_review_blocked"}
            ]
            joint_warnings = [
                iss
                for iss in local_rev.get("issues", [])
                if iss.get("introduced", True)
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
                    f"检测到局部修改误伤非目标图元：范围外异常变更 {len(unexpected)} 项 "
                    f"({', '.join(('#' + str(u['handle']) + ':' + str(u['change']) if isinstance(u, dict) else '#' + str(u)) for u in unexpected[:6])})"
                    + (
                        f"，选区框外几何丢失/异动 {len(out_box_violations)} 处 ({out_box_violations[:3]})"
                        if out_box_violations
                        else ""
                    )
                    + (f"，伴随填充脱离/局部审查异常 {len(collateral_issues)} 处" if collateral_issues else "")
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
            before_doc_for_ledger = ezdxf.readfile(resolved_baseline)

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
    existing_deliv = (
        Path(delivery_evidence_path).expanduser().resolve(strict=True)
        if delivery_evidence_path is not None
        else _discover_companion_file(base_dir, ("delivery-evidence.json",))
    )
    should_run_native = bool(run_native_delivery) if run_native_delivery is not None else (tier == "delivery")

    if existing_deliv is not None and not run_native_delivery:
        fresh_deliv = verify_delivery_evidence_freshness(
            existing_deliv,
            expected_dxf_sha256=dxf_sha,
        )
        raw_deliv_data = json.loads(existing_deliv.read_text(encoding="utf-8"))
        bound_artifacts["delivery_evidence"] = {
            "path": str(existing_deliv),
            "sha256": sha256_file(existing_deliv),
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
            deliv_st: CheckStatus = raw_deliv_data.get("status", "pending_confirmation")
            miss_deliv = list(raw_deliv_data.get("missing_evidence") or [])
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
            deliv_rep = run_formal_delivery_verification(
                dxf_path,
                output_dir=explicit_deliv_dir,
                plot_layouts=plot_layouts,
                driver_preference=driver_preference,
                ctb_path=ctb_path,
            )
            ev_file = Path(deliv_rep["evidence_path"])
            bound_artifacts["delivery_evidence"] = {
                "path": str(ev_file),
                "sha256": sha256_file(ev_file),
            }
        else:
            with tempfile.TemporaryDirectory(prefix="cad-acceptance-delivery-") as tmp_deliv_dir:
                deliv_rep = run_formal_delivery_verification(
                    dxf_path,
                    output_dir=Path(tmp_deliv_dir),
                    plot_layouts=plot_layouts,
                    driver_preference=driver_preference,
                    ctb_path=ctb_path,
                )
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
    # Aggregate Verdict
    # -------------------------------------------------------------------------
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


def verify_acceptance_report_freshness(
    report_or_path: dict[str, Any] | Path | str,
    *,
    expected_target_dxf: Path | str | None = None,
) -> dict[str, Any]:
    """Verify that every artifact bound in `acceptance-report.json` still has its exact SHA-256."""
    rp: Path | None = None
    if isinstance(report_or_path, (Path, str)):
        rp = Path(report_or_path).expanduser().resolve(strict=True)
        payload = json.loads(rp.read_text(encoding="utf-8"))
    else:
        payload = dict(report_or_path)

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
    if anchor_dir is None:
        raw_t = (payload.get("target_dxf") or {}).get("path")
        if isinstance(raw_t, str) and Path(raw_t).is_absolute() and ".." not in Path(raw_t).parts:
            anchor_dir = Path(raw_t).resolve(strict=False).parent

    mismatches: list[str] = []
    bound = payload.get("bound_artifacts") or {}
    if not bound and "target_dxf" in payload:
        bound = {"target_dxf": payload["target_dxf"]}

    for role, info in bound.items():
        if not isinstance(info, dict) or "path" not in info or "sha256" not in info:
            continue
        raw_p_str = info["path"]
        if anchor_dir is not None:
            p = _resolve_contained_secondary_path(
                raw_p_str,
                report_dir=anchor_dir,
                allow_parent_workspace=True,
                extra_roots=extra_roots,
            )
            if p is None:
                mismatches.append(f"{role}:unsafe_path")
                continue
        else:
            if (
                not isinstance(raw_p_str, str)
                or "\x00" in raw_p_str
                or ".." in Path(raw_p_str.replace("\\", "/")).parts
                or not Path(raw_p_str).is_absolute()
            ):
                mismatches.append(f"{role}:unsafe_path")
                continue
            p = Path(raw_p_str).resolve(strict=False)

        if not p.is_file():
            mismatches.append(f"{role}:missing_file:{p.name}")
            continue
        cur_sha = sha256_file(p)
        if cur_sha.lower() != str(info["sha256"]).lower():
            mismatches.append(
                f"{role}:sha256_changed(recorded={str(info['sha256'])[:12]},actual={cur_sha[:12]})"
            )

    if exp_p is not None:
        exp_sha = sha256_file(exp_p)
        rec_target_sha = str((payload.get("target_dxf") or {}).get("sha256", "")).lower()
        if rec_target_sha and rec_target_sha != exp_sha.lower():
            tag = f"target_dxf:sha256_changed(recorded={rec_target_sha[:12]},actual={exp_sha[:12]})"
            if tag not in mismatches:
                mismatches.append(tag)

    return {
        "fresh": len(mismatches) == 0,
        "recorded_status": payload.get("status"),
        "recorded_tier": payload.get("tier"),
        "mismatches": mismatches,
    }
