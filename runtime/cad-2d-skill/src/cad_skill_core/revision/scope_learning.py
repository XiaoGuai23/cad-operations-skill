"""Selection Scope Proposal, Multi-Part Bolt-Group Attribution, and Undo-Aware Preference Learning.

Implements the closed-loop learning & multi-part attribution workflow for CAD local revisions:
1. `detect_hole_groups_and_propose_scope`:
   Resolves which local part instance owns the clicked hole or contour on multi-part sheets
   (combining enclosing flange contours, `CENTER` pitch circles, and rotation-invariant
   circumcircle/angular bolt-pattern regularity), isolating that part's peer mounting holes
   from both other parts' holes and same-part off-PCD distractor holes.
2. `record_selection_feedback`:
   Persists `original_prompt`, `picked_handles`, `candidate_group_handles`, `proposed_handles`,
   `confirmed_handles`, `added_handles`, `removed_handles`, `manual_adjustment_count`,
   `correction_category`, and `undone` into `.cad-memory/selection-feedback.jsonl`.
   - Distinguishes `cross_part_attribution_fix` from `within_part_scope_choice` so removing
     another part's holes never mis-teaches a left/right spatial bias or `picked_only` habit.
   - Persists project preferences only on explicit project-level statements and never stores diameters.
3. `mark_selection_feedback_undone`:
   Marks a revision's selection feedback record as `undone=True` when the user reverts/undoes it,
   and downgrades any preference observation tied to that undone turn.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
import json
from math import atan2, hypot, isclose, pi
from pathlib import Path
import re
import uuid
from typing import Any, Literal

import ezdxf
from ezdxf import bbox

from .common import atomic_write_text, get_path_rlock, ocs_to_wcs_2d, sha256_file

_DOC_UNIT_MM: dict[int, float] = {
    1: 25.4,
    2: 304.8,
    4: 1.0,
    5: 10.0,
    6: 1000.0,
}

_SKIP_GEOM_LAYERS = {"FRAME", "BORDER", "TITLE", "DIM", "HATCH", "TEXT"}

_EXPLICIT_SINGLE_SCOPE_RE = re.compile(
    r"(?:这个孔|这一个孔|此孔|该孔|当前孔|所点的?孔|选中的?这一个|单孔|只改这一个|仅改这一个|只改此孔|"
    r"\bthis\s+(?:one\s+)?hole\b|\bsingle\s+hole\b|\bonly\s+this\s+hole\b)",
    re.IGNORECASE,
)

_EXPLICIT_GROUP_SCOPE_RE = re.compile(
    r"(?:(?:这(?:一)?|该|本)\s*(?:组|圈)(?:安装孔|螺栓孔|法兰孔|通孔|圆孔|孔)?|"
    r"(?:这|全部|所有)\s*(?:\d+|两|二|三|四|五|六|七|八|十|十二|几)\s*个(?:安装孔|螺栓孔|法兰孔|孔)?|"
    r"(?:全部|所有|整组|同组|一圈|整圈)\s*(?:安装孔|螺栓孔|法兰孔|孔)|"
    r"(?:这些孔|同组孔|这组孔)|"
    r"(?:安装孔|螺栓孔)[^\n，,。；;]{0,8}(?:都|全部|统一|一起)|"
    r"这次[^\n，,。；;]{0,6}(?:整组|同组|全部|都)改|"
    r"\ball\s+(?:mounting\s+|bolt\s+)?holes\b|\bthis\s+(?:hole\s+)?group\b|\bwhole\s+group\b|\bsame\s+group\b)",
    re.IGNORECASE,
)

_GROUP_NOUN_RE = re.compile(
    r"(?:安装孔|螺栓孔|法兰孔|孔组|这(?:一)?组孔|同组孔|\bmounting\s+holes?\b|\bbolt\s+holes?\b)",
    re.IGNORECASE,
)

_NON_BOLT_CIRCLE_NOUN_RE = re.compile(
    r"(?:外径|外圆|内径|中心孔|轴孔|内孔|\bouter\s+diameter\b|\bbore\b)",
    re.IGNORECASE,
)

_TARGET_DIAM_RE = re.compile(
    r"(?:改到|改为|改成|扩到|扩大到|缩到|设为|调整为|变成)\s*[⌀∅ØøΦφ]?\s*(?P<d1>\d+(?:\.\d+)?)"
    r"|[⌀∅ØøΦφ]\s*(?P<d2>\d+(?:\.\d+)?)",
    re.IGNORECASE,
)


def default_selection_feedback_path(workspace_root: Path | str) -> Path:
    return Path(workspace_root).expanduser().resolve() / ".cad-memory" / "selection-feedback.jsonl"


def extract_target_diameter_from_prompt(prompt_text: str) -> float | None:
    txt = (prompt_text or "").strip()
    if not txt:
        return None
    for m in _TARGET_DIAM_RE.finditer(txt):
        raw = m.group("d1") or m.group("d2")
        if raw:
            val = float(raw)
            if val > 0:
                return val
    return None


def _seat_label_zh(cx_mm: float, cy_mm: float, ref_cx_mm: float, ref_cy_mm: float, idx: int) -> str:
    dx = cx_mm - ref_cx_mm
    dy = cy_mm - ref_cy_mm
    if hypot(dx, dy) < 1.0:
        return f"孔#{idx + 1}"
    deg = (atan2(dy, dx) * 180.0 / pi + 360.0) % 360.0
    if deg < 22.5 or deg >= 337.5:
        return "右孔"
    if 67.5 <= deg < 112.5:
        return "上孔"
    if 157.5 <= deg < 202.5:
        return "左孔"
    if 247.5 <= deg < 292.5:
        return "下孔"
    return f"{round(deg)}°孔"


def _circumcircle_mm(
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
) -> tuple[float, float, float] | None:
    ax, ay = p1
    bx, by = p2
    cx, cy = p3
    d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-6:
        return None
    a2 = ax * ax + ay * ay
    b2 = bx * bx + by * by
    c2 = cx * cx + cy * cy
    ux = (a2 * (by - cy) + b2 * (cy - ay) + c2 * (ay - by)) / d
    uy = (a2 * (cx - bx) + b2 * (ax - cx) + c2 * (bx - ax)) / d
    r = hypot(ax - ux, ay - uy)
    if r <= 0.0 or r > 50000.0:
        return None
    return ux, uy, r


def _angular_regularity(
    pts_xy: Sequence[tuple[float, float]],
    cx: float,
    cy: float,
) -> tuple[bool, float]:
    """Check whether `k >= 3` points surround `(cx, cy)` with near-uniform bolt-circle angular spacing."""
    k = len(pts_xy)
    if k < 3:
        return False, 999.0
    angles = sorted((atan2(py - cy, px - cx) + 2.0 * pi) % (2.0 * pi) for px, py in pts_xy)
    gaps = [angles[i + 1] - angles[i] for i in range(k - 1)]
    gaps.append((angles[0] + 2.0 * pi) - angles[-1])
    # Must surround `(cx, cy)` (not sit on one narrow side of a giant circle spanning two parts)
    if max(gaps) > pi * 1.12:
        return False, 999.0
    expected_step = (2.0 * pi) / k
    max_rel_err = max(abs(g - expected_step) / expected_step for g in gaps)
    return max_rel_err <= 0.20, max_rel_err


def _sort_holes_ccw_from_zero(
    holes: Sequence[dict[str, Any]],
    cx_mm: float,
    cy_mm: float,
) -> list[dict[str, Any]]:
    def _angle_key(item: dict[str, Any]) -> float:
        deg = (atan2(item["cy_mm"] - cy_mm, item["cx_mm"] - cx_mm) * 180.0 / pi + 360.0) % 360.0
        # Snap near-zero angles (e.g. 359.99°) to 0° so standard right hole comes first
        return 0.0 if deg >= 359.5 else deg

    return sorted(holes, key=_angle_key)


def _find_best_circumcircle_bolt_ring(
    anchor: dict[str, Any],
    candidate_holes: Sequence[dict[str, Any]],
    rim_circles: Sequence[dict[str, Any]],
    center_circles: Sequence[dict[str, Any]],
) -> tuple[tuple[float, float], float, list[dict[str, Any]]] | None:
    """Recover owning `(cx, cy), pcd_radius_mm, ring_holes` purely from hole arrangement when no local contour pins it."""
    ax, ay, ar = anchor["cx_mm"], anchor["cy_mm"], anchor["radius_mm"]
    same_size = [
        c
        for c in candidate_holes
        if c["handle"] != anchor["handle"]
        and abs(c["radius_mm"] - ar) <= max(0.35, ar * 0.12)
        and (c["layer"] == anchor["layer"] or anchor["layer"] in {"OUTLINE", "0", "FLANGE_BOLTS"})
    ]
    pool = same_size if len(same_size) >= 2 else [c for c in candidate_holes if c["handle"] != anchor["handle"]]
    if len(pool) < 2:
        return None

    # Sort pool by proximity to anchor so local neighbors are evaluated first (caps combinatorics cleanly)
    pool_near = sorted(pool, key=lambda c: hypot(c["cx_mm"] - ax, c["cy_mm"] - ay))[:24]

    seen_centers: list[tuple[float, float, float]] = []
    best_score: tuple[int, float, int, float] | None = None
    best_result: tuple[tuple[float, float], float, list[dict[str, Any]]] | None = None

    for i in range(len(pool_near)):
        for j in range(i + 1, len(pool_near)):
            cc = _circumcircle_mm(
                (ax, ay),
                (pool_near[i]["cx_mm"], pool_near[i]["cy_mm"]),
                (pool_near[j]["cx_mm"], pool_near[j]["cy_mm"]),
            )
            if cc is None:
                continue
            cx, cy, r_pcd = cc
            if r_pcd <= max(1.5, ar * 1.35):
                continue
            r_tol = max(0.65, r_pcd * 0.025)
            if any(hypot(cx - scx, cy - scy) <= 0.8 and abs(r_pcd - sr) <= 0.8 for scx, scy, sr in seen_centers):
                continue
            seen_centers.append((cx, cy, r_pcd))

            ring = [
                c
                for c in candidate_holes
                if abs(hypot(c["cx_mm"] - cx, c["cy_mm"] - cy) - r_pcd) <= r_tol
                and abs(c["radius_mm"] - ar) <= max(0.5, ar * 0.35)
                and (c["layer"] == anchor["layer"] or anchor["layer"] in {"OUTLINE", "0", "FLANGE_BOLTS"})
            ]
            if len(ring) < 3:
                continue

            # Reject if a rim circle separates some ring holes from others (cross-part false circle!)
            crosses_part_rim = False
            for rim in rim_circles:
                inside_flags = [
                    hypot(h["cx_mm"] - rim["cx_mm"], h["cy_mm"] - rim["cy_mm"]) + h["radius_mm"] < rim["radius_mm"] * 0.995
                    for h in ring
                ]
                if any(inside_flags) and not all(inside_flags):
                    crosses_part_rim = True
                    break
            if crosses_part_rim:
                continue

            is_uniform, rel_err = _angular_regularity([(h["cx_mm"], h["cy_mm"]) for h in ring], cx, cy)
            if not is_uniform:
                continue

            has_pc = int(
                any(
                    hypot(pc["cx_mm"] - cx, pc["cy_mm"] - cy) <= 1.2 and abs(pc["radius_mm"] - r_pcd) <= r_tol
                    for pc in center_circles
                )
            )
            # Prefer matching pitch circle, then tightest local bolt radius `-r_pcd`, then more bolts, then lowest angular error
            score = (has_pc, -round(r_pcd, 2), len(ring), -rel_err)
            if best_score is None or score > best_score:
                best_score = score
                best_result = ((cx, cy), r_pcd, _sort_holes_ccw_from_zero(ring, cx, cy))

    return best_result


def detect_hole_groups_and_propose_scope(
    dxf_source: Path | str | ezdxf.document.Drawing,
    *,
    picked_handles: Sequence[str],
    prompt_text: str = "",
    preference_memory_path: Path | str | None = None,
) -> dict[str, Any]:
    """Identify the owning local part's bolt-circle hole group and propose initial selection handles."""
    doc = ezdxf.readfile(Path(dxf_source)) if isinstance(dxf_source, (str, Path)) else dxf_source
    units_code = int(getattr(doc, "units", 4) or 4)
    scale_mm = _DOC_UNIT_MM.get(units_code, 1.0)
    msp = doc.modelspace()

    solid_circles: list[dict[str, Any]] = []
    center_circles: list[dict[str, Any]] = []
    center_lines: list[tuple[str, float, float, float, float]] = []
    closed_polys: list[dict[str, Any]] = []
    entity_by_h: dict[str, Any] = {}

    for ent in msp:
        if not ent.is_alive:
            continue
        eh = str(ent.dxf.handle).upper()
        entity_by_h[eh] = ent
        dt = ent.dxftype()
        lyr = str(ent.dxf.get("layer", "")).upper()

        if dt == "CIRCLE":
            wcx, wcy = ocs_to_wcs_2d(ent, ent.dxf.center)
            item = {
                "handle": eh,
                "layer": lyr,
                "cx_mm": wcx * scale_mm,
                "cy_mm": wcy * scale_mm,
                "radius_mm": float(ent.dxf.radius) * scale_mm,
                "diameter_mm": round(2.0 * float(ent.dxf.radius) * scale_mm, 4),
            }
            if "CENTER" in lyr or "AXIS" in lyr:
                center_circles.append(item)
            elif lyr not in _SKIP_GEOM_LAYERS:
                solid_circles.append(item)
        elif dt == "ARC" and ("CENTER" in lyr or "AXIS" in lyr):
            span_deg = (float(ent.dxf.end_angle) - float(ent.dxf.start_angle)) % 360.0
            if span_deg == 0.0 or span_deg >= 240.0:
                wcx, wcy = ocs_to_wcs_2d(ent, ent.dxf.center)
                center_circles.append(
                    {
                        "handle": eh,
                        "layer": lyr,
                        "cx_mm": wcx * scale_mm,
                        "cy_mm": wcy * scale_mm,
                        "radius_mm": float(ent.dxf.radius) * scale_mm,
                        "diameter_mm": round(2.0 * float(ent.dxf.radius) * scale_mm, 4),
                    }
                )
        elif dt == "LINE" and ("CENTER" in lyr or "AXIS" in lyr):
            center_lines.append(
                (
                    eh,
                    float(ent.dxf.start.x) * scale_mm,
                    float(ent.dxf.start.y) * scale_mm,
                    float(ent.dxf.end.x) * scale_mm,
                    float(ent.dxf.end.y) * scale_mm,
                )
            )
        elif dt in {"LWPOLYLINE", "POLYLINE"} and lyr not in _SKIP_GEOM_LAYERS and "CENTER" not in lyr:
            is_closed = bool(getattr(ent, "closed", False) or getattr(ent, "is_closed", False))
            if is_closed:
                try:
                    ext = bbox.extents([ent])
                except Exception:
                    ext = None
                if ext is not None and ext.has_data:
                    x0, y0 = float(ext.extmin.x) * scale_mm, float(ext.extmin.y) * scale_mm
                    x1, y1 = float(ext.extmax.x) * scale_mm, float(ext.extmax.y) * scale_mm
                    w, h = x1 - x0, y1 - y0
                    if w > 4.0 and h > 4.0:
                        closed_polys.append(
                            {
                                "handle": eh,
                                "layer": lyr,
                                "x0": x0,
                                "y0": y0,
                                "x1": x1,
                                "y1": y1,
                                "cx_mm": 0.5 * (x0 + x1),
                                "cy_mm": 0.5 * (y0 + y1),
                                "area_mm2": w * h,
                            }
                        )

    # 1. Separate per-part outer rims & concentric central bores from candidate mounting/feature holes
    rim_handles: set[str] = set()
    bore_handles: set[str] = set()

    for c in solid_circles:
        enclosed_off_center = [
            other
            for other in solid_circles
            if other["handle"] != c["handle"]
            and c["radius_mm"] >= other["radius_mm"] * 2.05
            and hypot(other["cx_mm"] - c["cx_mm"], other["cy_mm"] - c["cy_mm"]) > max(1.2, other["radius_mm"] * 1.05)
            and hypot(other["cx_mm"] - c["cx_mm"], other["cy_mm"] - c["cy_mm"]) + other["radius_mm"] < c["radius_mm"] * 0.995
        ]
        encloses_pitch_circle = any(
            hypot(pc["cx_mm"] - c["cx_mm"], pc["cy_mm"] - c["cy_mm"]) <= 1.5
            and c["radius_mm"] > pc["radius_mm"] * 1.03
            for pc in center_circles
        )
        if len(enclosed_off_center) >= 2 or encloses_pitch_circle:
            rim_handles.add(c["handle"])

    rim_circles = [c for c in solid_circles if c["handle"] in rim_handles]

    for c in solid_circles:
        if c["handle"] in rim_handles:
            continue
        concentric_rim = next(
            (
                rim
                for rim in rim_circles
                if hypot(c["cx_mm"] - rim["cx_mm"], c["cy_mm"] - rim["cy_mm"]) <= 1.5
                and c["radius_mm"] >= rim["radius_mm"] * 0.16
            ),
            None,
        )
        concentric_pc = next(
            (
                pc
                for pc in center_circles
                if hypot(c["cx_mm"] - pc["cx_mm"], c["cy_mm"] - pc["cy_mm"]) <= 1.5
                and c["radius_mm"] < pc["radius_mm"] * 0.92
                and sum(
                    1
                    for h in solid_circles
                    if h["handle"] != c["handle"]
                    and abs(hypot(h["cx_mm"] - pc["cx_mm"], h["cy_mm"] - pc["cy_mm"]) - pc["radius_mm"])
                    <= max(0.65, pc["radius_mm"] * 0.03)
                )
                >= 2
            ),
            None,
        )
        if concentric_rim is not None or concentric_pc is not None:
            bore_handles.add(c["handle"])

    candidate_holes = [
        c for c in solid_circles if c["handle"] not in rim_handles and c["handle"] not in bore_handles
    ]
    if not candidate_holes and solid_circles:
        candidate_holes = list(solid_circles)

    solid_by_h = {c["handle"]: c for c in solid_circles}
    cand_by_h = {c["handle"]: c for c in candidate_holes}
    pc_by_h = {c["handle"]: c for c in center_circles}
    poly_by_h = {p["handle"]: p for p in closed_polys}

    picked_raw = [str(h).strip().upper() for h in picked_handles if str(h).strip()]
    picked_holes = [h for h in picked_raw if h in cand_by_h]

    resolved_from_part_contour = False
    part_center_mm: tuple[float, float] | None = None
    part_outer_radius_mm: float | None = None
    enclosing_contour_handles: list[str] = []
    matched_pc_handle: str | None = None
    peer_bolt_items: list[dict[str, Any]] = []

    # 2A. Anchor is one or more candidate holes -> trace owning part contour + pitch circle + bolt arrangement
    if picked_holes:
        anchor = cand_by_h[picked_holes[0]]
        ax, ay, ar = anchor["cx_mm"], anchor["cy_mm"], anchor["radius_mm"]

        # Signal 1: Smallest enclosing circular rim contour around anchor
        enclosing_rims = sorted(
            [
                rim
                for rim in rim_circles
                if hypot(ax - rim["cx_mm"], ay - rim["cy_mm"]) + ar < rim["radius_mm"] * 0.995
                and hypot(ax - rim["cx_mm"], ay - rim["cy_mm"]) > max(1.2, ar * 1.05)
            ],
            key=lambda r: r["radius_mm"],
        )
        if enclosing_rims:
            inner_rim = enclosing_rims[0]
            # Group concentric rims belonging to this exact local part (without swallowing disjoint parts)
            same_ctr_rims = [
                rim
                for rim in enclosing_rims
                if hypot(rim["cx_mm"] - inner_rim["cx_mm"], rim["cy_mm"] - inner_rim["cy_mm"]) <= 1.5
            ]
            outer_rim = same_ctr_rims[-1]
            part_center_mm = (outer_rim["cx_mm"], outer_rim["cy_mm"])
            part_outer_radius_mm = outer_rim["radius_mm"]
            enclosing_contour_handles = [r["handle"] for r in same_ctr_rims]

        # Signal 2: `CENTER` pitch circle passing through anchor
        matching_pcs = [
            pc
            for pc in center_circles
            if abs(hypot(ax - pc["cx_mm"], ay - pc["cy_mm"]) - pc["radius_mm"]) <= max(0.65, pc["radius_mm"] * 0.03)
            and pc["radius_mm"] > ar * 1.2
            and (
                part_center_mm is None
                or hypot(pc["cx_mm"] - part_center_mm[0], pc["cy_mm"] - part_center_mm[1]) <= 2.0
            )
        ]
        if matching_pcs:
            pc0 = min(matching_pcs, key=lambda pc: abs(hypot(ax - pc["cx_mm"], ay - pc["cy_mm"]) - pc["radius_mm"]))
            matched_pc_handle = pc0["handle"]
            if part_center_mm is None:
                part_center_mm = (pc0["cx_mm"], pc0["cy_mm"])

        # Signal 3: Smallest local closed polyline contour (only if it encloses a single part, not multiple rims)
        enclosing_poly: dict[str, Any] | None = None
        if part_center_mm is None and closed_polys:
            cand_polys = sorted(
                [
                    p
                    for p in closed_polys
                    if p["x0"] <= ax - ar and ax + ar <= p["x1"] and p["y0"] <= ay - ar and ay + ar <= p["y1"]
                ],
                key=lambda p: p["area_mm2"],
            )
            if cand_polys:
                enclosing_poly = cand_polys[0]
                enclosing_contour_handles.append(enclosing_poly["handle"])

        # Resolve peer bolt ring around `part_center_mm` if pinned by circular rim or pitch circle
        if part_center_mm is not None:
            pcx, pcy = part_center_mm
            anchor_r = hypot(ax - pcx, ay - pcy)
            r_tol = max(0.65, anchor_r * 0.025)
            if anchor_r > 1.5:
                same_ring = [
                    c
                    for c in candidate_holes
                    if abs(hypot(c["cx_mm"] - pcx, c["cy_mm"] - pcy) - anchor_r) <= r_tol
                    and (
                        part_outer_radius_mm is None
                        or hypot(c["cx_mm"] - pcx, c["cy_mm"] - pcy) + c["radius_mm"] < part_outer_radius_mm * 0.995
                    )
                    and (c["layer"] == anchor["layer"] or anchor["layer"] in {"OUTLINE", "0", "FLANGE_BOLTS"})
                ]
                if len(same_ring) >= 3 or matched_pc_handle is not None or (len(same_ring) >= 2 and anchor["layer"] == "FLANGE_BOLTS"):
                    peer_bolt_items = _sort_holes_ccw_from_zero(same_ring, pcx, pcy)

        # Signal 4: Circumcircle + angular bolt-arrangement regularity (handles non-circular plates & multi-mount sheets!)
        if not peer_bolt_items:
            local_pool = candidate_holes
            if enclosing_poly is not None:
                local_pool = [
                    c
                    for c in candidate_holes
                    if enclosing_poly["x0"] <= c["cx_mm"] <= enclosing_poly["x1"]
                    and enclosing_poly["y0"] <= c["cy_mm"] <= enclosing_poly["y1"]
                ]
            cc_match = _find_best_circumcircle_bolt_ring(anchor, local_pool, rim_circles, center_circles)
            if cc_match is not None:
                part_center_mm, pcd_r_found, peer_bolt_items = cc_match
                if part_outer_radius_mm is None:
                    part_outer_radius_mm = pcd_r_found + anchor["radius_mm"] * 2.5
            else:
                peer_bolt_items = [cand_by_h[h] for h in picked_holes if h in cand_by_h]
                if part_center_mm is None and peer_bolt_items:
                    part_center_mm = (peer_bolt_items[0]["cx_mm"], peer_bolt_items[0]["cy_mm"])

    # 2B. User clicked a part's outer contour / central bore / pitch circle / centerline and asked about holes
    elif picked_raw and not _NON_BOLT_CIRCLE_NOUN_RE.search(prompt_text or ""):
        wants_holes = bool(_GROUP_NOUN_RE.search(prompt_text or "") or "孔" in (prompt_text or ""))
        ref_ctr: tuple[float, float] | None = None
        ref_outer_r: float | None = None

        for h in picked_raw:
            if h in solid_by_h:
                sc = solid_by_h[h]
                ref_ctr = (sc["cx_mm"], sc["cy_mm"])
                same_rims = [
                    rim
                    for rim in rim_circles
                    if hypot(rim["cx_mm"] - sc["cx_mm"], rim["cy_mm"] - sc["cy_mm"]) <= 1.5
                ]
                ref_outer_r = max((r["radius_mm"] for r in same_rims), default=sc["radius_mm"])
                enclosing_contour_handles = [r["handle"] for r in same_rims] or [h]
                break
            if h in pc_by_h:
                pc = pc_by_h[h]
                ref_ctr = (pc["cx_mm"], pc["cy_mm"])
                matched_pc_handle = h
                same_rims = [
                    rim
                    for rim in rim_circles
                    if hypot(rim["cx_mm"] - pc["cx_mm"], rim["cy_mm"] - pc["cy_mm"]) <= 1.5
                ]
                ref_outer_r = max((r["radius_mm"] for r in same_rims), default=pc["radius_mm"] * 1.45)
                enclosing_contour_handles = [r["handle"] for r in same_rims]
                break
            if h in poly_by_h:
                pl = poly_by_h[h]
                ref_ctr = (pl["cx_mm"], pl["cy_mm"])
                ref_outer_r = 0.5 * hypot(pl["x1"] - pl["x0"], pl["y1"] - pl["y0"])
                enclosing_contour_handles = [h]
                break
            for lh, lx0, ly0, lx1, ly1 in center_lines:
                if lh == h:
                    mx, my = 0.5 * (lx0 + lx1), 0.5 * (ly0 + ly1)
                    near_rim = min(
                        rim_circles,
                        key=lambda r: hypot(r["cx_mm"] - mx, r["cy_mm"] - my),
                        default=None,
                    )
                    if near_rim is not None and hypot(near_rim["cx_mm"] - mx, near_rim["cy_mm"] - my) <= near_rim["radius_mm"] * 0.5:
                        ref_ctr = (near_rim["cx_mm"], near_rim["cy_mm"])
                        ref_outer_r = near_rim["radius_mm"]
                        enclosing_contour_handles = [near_rim["handle"]]
                    break

        if wants_holes and ref_ctr is not None and ref_outer_r is not None:
            rcx, rcy = ref_ctr
            local_cands = [
                c
                for c in candidate_holes
                if 1.5 < hypot(c["cx_mm"] - rcx, c["cy_mm"] - rcy)
                and hypot(c["cx_mm"] - rcx, c["cy_mm"] - rcy) + c["radius_mm"] < ref_outer_r * 0.995
            ]
            # Cluster local holes by polar radius around `ref_ctr`
            ring_clusters: list[tuple[float, list[dict[str, Any]]]] = []
            for c in local_cands:
                rp = hypot(c["cx_mm"] - rcx, c["cy_mm"] - rcy)
                placed = False
                for idx_cl, (mean_rp, members) in enumerate(ring_clusters):
                    if abs(rp - mean_rp) <= max(0.65, mean_rp * 0.025):
                        members.append(c)
                        ring_clusters[idx_cl] = (
                            sum(hypot(m["cx_mm"] - rcx, m["cy_mm"] - rcy) for m in members) / len(members),
                            members,
                        )
                        placed = True
                        break
                if not placed:
                    ring_clusters.append((rp, [c]))

            valid_rings = [(rp, mems) for rp, mems in ring_clusters if len(mems) >= 2]
            if valid_rings:
                def _ring_rank(item: tuple[float, list[dict[str, Any]]]) -> tuple[int, int, float]:
                    rp_val, mems = item
                    on_pc = int(
                        any(
                            hypot(pc["cx_mm"] - rcx, pc["cy_mm"] - rcy) <= 1.5
                            and abs(pc["radius_mm"] - rp_val) <= max(0.65, rp_val * 0.03)
                            for pc in center_circles
                        )
                    )
                    return (on_pc, len(mems), -rp_val)

                best_rp, best_mems = max(valid_rings, key=_ring_rank)
                del best_rp
                part_center_mm = ref_ctr
                part_outer_radius_mm = ref_outer_r
                peer_bolt_items = _sort_holes_ccw_from_zero(best_mems, rcx, rcy)
                resolved_from_part_contour = True

    # Fallback if user picked non-bolt circles (e.g. resizing central bore or outer circle directly)
    if not picked_holes and not resolved_from_part_contour:
        picked_holes = [h for h in picked_raw if h in solid_by_h]

    peer_bolt_handles = [c["handle"] for c in peer_bolt_items] if peer_bolt_items else list(picked_holes)
    peer_set = set(peer_bolt_handles)

    # Separate same-part off-PCD distractors from OTHER parts' holes on the sheet
    same_part_distractor_handles: list[str] = []
    other_part_hole_handles: list[str] = []
    for c in candidate_holes:
        ch = c["handle"]
        if ch in peer_set:
            continue
        if (
            part_center_mm is not None
            and part_outer_radius_mm is not None
            and hypot(c["cx_mm"] - part_center_mm[0], c["cy_mm"] - part_center_mm[1]) + c["radius_mm"]
            < part_outer_radius_mm * 0.995
        ):
            same_part_distractor_handles.append(ch)
        else:
            other_part_hole_handles.append(ch)

    # Read confirmed `hole_revision_scope` from `.cad-memory/project-preferences.json` if available
    learned_scope: str | None = None
    if preference_memory_path is not None:
        from cad_skill_core.standards.preference_memory import load_preference_store

        mem_p = Path(preference_memory_path).expanduser().resolve()
        if mem_p.is_file():
            store = load_preference_store(mem_p)
            for entry in store.entries:
                if (
                    entry.key == "hole_revision_scope"
                    and entry.status == "confirmed"
                    and entry.part_family in {"flange", "*"}
                ):
                    learned_scope = str(entry.value)
                    if entry.part_family == "flange":
                        break

    # Strip meta-teaching clauses ("以后我点一个孔就只改一个") before inspecting current-turn scope intent
    clauses = [c.strip() for c in re.split(r"[，,。；;\n]+", prompt_text or "") if c.strip()]
    action_clauses = [
        c
        for c in clauses
        if not re.search(r"(?:以后|今后|默认|记住|本项目).*?(?:点一个|只改一个|整组)", c)
    ]
    turn_text = "，".join(action_clauses) if action_clauses else (prompt_text or "")

    scope_intent: Literal["explicit_single", "explicit_group", "ambiguous"]
    if _EXPLICIT_SINGLE_SCOPE_RE.search(turn_text):
        scope_intent = "explicit_single"
        proposed = list(picked_holes) if picked_holes else peer_bolt_handles[:1]
        scope_source = "prompt_explicit_single"
    elif _EXPLICIT_GROUP_SCOPE_RE.search(turn_text):
        scope_intent = "explicit_group"
        proposed = list(peer_bolt_handles) if peer_bolt_handles else list(picked_holes)
        scope_source = "prompt_explicit_group"
    elif resolved_from_part_contour and peer_bolt_handles:
        scope_intent = "explicit_group"
        proposed = list(peer_bolt_handles)
        scope_source = "part_contour_bolt_group"
    else:
        scope_intent = "ambiguous"
        if len(picked_holes) > 1:
            proposed = list(picked_holes)
            scope_source = "multi_picked_explicit"
        elif learned_scope == "picked_only":
            proposed = list(picked_holes)
            scope_source = "project_preference:picked_only"
        elif learned_scope == "same_bolt_circle" and len(peer_bolt_handles) > 1:
            proposed = list(peer_bolt_handles)
            scope_source = "project_preference:same_bolt_circle"
        elif _GROUP_NOUN_RE.search(turn_text) and len(peer_bolt_handles) > 1:
            proposed = list(peer_bolt_handles)
            scope_source = "default_bolt_group"
        else:
            proposed = list(picked_holes)
            scope_source = "default_picked_only"

    ref_cx = part_center_mm[0] if part_center_mm is not None else 0.0
    ref_cy = part_center_mm[1] if part_center_mm is not None else 0.0
    pcd_mm = (
        round(2.0 * hypot(peer_bolt_items[0]["cx_mm"] - ref_cx, peer_bolt_items[0]["cy_mm"] - ref_cy), 4)
        if peer_bolt_items and part_center_mm is not None
        else None
    )

    group_items = peer_bolt_items if peer_bolt_items else [solid_by_h[h] for h in peer_bolt_handles if h in solid_by_h]
    candidate_holes_detail = [
        {
            **item,
            "pcd_radius_mm": round(hypot(item["cx_mm"] - ref_cx, item["cy_mm"] - ref_cy), 4)
            if part_center_mm is not None
            else 0.0,
            "seat_label_zh": _seat_label_zh(item["cx_mm"], item["cy_mm"], ref_cx, ref_cy, idx),
        }
        for idx, item in enumerate(group_items)
    ]

    part_instance = (
        {
            "center_mm": [round(ref_cx, 4), round(ref_cy, 4)],
            "outer_radius_mm": round(part_outer_radius_mm, 4) if part_outer_radius_mm is not None else None,
            "pcd_mm": pcd_mm,
            "enclosing_contour_handles": enclosing_contour_handles,
            "pitch_circle_handle": matched_pc_handle,
        }
        if part_center_mm is not None
        else None
    )

    block_reference_info: dict[str, Any] | None = None
    picked_inserts: list[tuple[str, str, list[float]]] = []
    for ph in picked_raw:
        pent = entity_by_h.get(ph)
        if pent is not None and pent.dxftype() == "INSERT":
            bname = str(pent.dxf.get("name", "") or "")
            virt_circles = [
                round(2.0 * float(ve.dxf.radius) * scale_mm, 4)
                for ve in pent.virtual_entities()
                if ve.dxftype() == "CIRCLE" and str(ve.dxf.get("layer", "")).upper() != "CENTER"
            ]
            if virt_circles:
                picked_inserts.append((ph, bname, virt_circles))
    if picked_inserts:
        sel_ins_handles = list(dict.fromkeys(item[0] for item in picked_inserts))
        sel_ins_set = set(sel_ins_handles)
        blk_names = list(dict.fromkeys(item[1] for item in picked_inserts))
        all_blk_handles = list(
            dict.fromkeys(
                str(e.dxf.handle).upper()
                for bname in blk_names
                for e in msp
                if e.is_alive
                and e.dxftype() == "INSERT"
                and str(e.dxf.get("name", "")).casefold() == bname.casefold()
            )
        )
        unsel_blk_handles = [h for h in all_blk_handles if h not in sel_ins_set]
        all_diams = sorted({d for _, _, vcs in picked_inserts for d in vcs})
        needs_choice = len(unsel_blk_handles) > 0
        b_label = "、".join(blk_names)
        block_reference_info = {
            "insert_handle": sel_ins_handles[0],
            "selected_insert_handles": sel_ins_handles,
            "selected_count": len(sel_ins_handles),
            "block_name": blk_names[0],
            "block_names": blk_names,
            "total_instances": len(all_blk_handles),
            "all_instance_handles": all_blk_handles,
            "unselected_instance_handles": unsel_blk_handles,
            "circle_diameters_mm": all_diams,
            "requires_block_scope_choice": needs_choice,
            "prompt_zh": (
                f"该圆孔来自块定义「{b_label}」（已选 {len(sel_ins_handles)} 处，全图共 {len(all_blk_handles)} 处引用）："
                f"请选择仅拆解已选的 {len(sel_ins_handles)} 处修改（single_instance），还是修改块定义同步更新全部 {len(all_blk_handles)} 处（block_definition）。"
                if needs_choice
                else f"已选中块「{b_label}」的全部 {len(sel_ins_handles)} 处实例。"
            ),
        }

    return {
        "picked_handles": picked_holes if picked_holes else picked_raw,
        "candidate_group_handles": peer_bolt_handles,
        "peer_bolt_handles": peer_bolt_handles,
        "distractor_hole_handles": same_part_distractor_handles,
        "other_part_hole_handles": other_part_hole_handles,
        "proposed_handles": proposed,
        "resolved_from_part_contour": resolved_from_part_contour,
        "part_instance": part_instance,
        "block_reference_info": block_reference_info,
        "scope_intent": scope_intent,
        "scope_source": scope_source,
        "learned_hole_revision_scope": learned_scope,
        "target_diameter_mm": extract_target_diameter_from_prompt(prompt_text),
        "candidate_holes_detail": candidate_holes_detail,
        "holes_detail": candidate_holes,
    }


def read_selection_feedback_ledger(ledger_path: Path | str) -> list[dict[str, Any]]:
    p = Path(ledger_path).expanduser().resolve()
    with get_path_rlock(p):
        if not p.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for line in p.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s:
                rows.append(json.loads(s))
        return rows


def _write_selection_feedback_ledger(ledger_path: Path | str, rows: list[dict[str, Any]]) -> Path:
    p = Path(ledger_path).expanduser().resolve()
    with get_path_rlock(p):
        body = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
        atomic_write_text(p, body, encoding="utf-8")
    return p


def record_selection_feedback(
    ledger_path: Path | str,
    *,
    original_prompt: str,
    dxf_path: Path | str,
    baseline_sha256: str,
    part_family: str = "flange",
    picked_handles: Sequence[str] | None = None,
    proposed_handles: Sequence[str] | None = None,
    confirmed_handles: Sequence[str] | None = None,
    preference_memory_path: Path | str | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    """Record original utterance + proposed scope + user-confirmed scope, and persist only explicit project habits."""
    from cad_skill_core.standards.preference_memory import (
        classify_feedback_scope,
        teach_preferences_with_scope_report,
    )

    picked = [str(h).strip().upper() for h in (picked_handles or []) if str(h).strip()]
    confirmed = [str(h).strip().upper() for h in (confirmed_handles or []) if str(h).strip()]
    proposed = (
        [str(h).strip().upper() for h in proposed_handles if str(h).strip()]
        if proposed_handles is not None
        else (picked or confirmed)
    )

    prop_set = set(proposed)
    conf_set = set(confirmed)
    added = sorted(conf_set - prop_set)
    removed = sorted(prop_set - conf_set)
    adjustments = len(added) + len(removed)
    first_try_exact = prop_set == conf_set and len(conf_set) > 0

    # Attribute whether any removed handles belonged to ANOTHER part on the sheet:
    # removing cross-part leakage is a part-attribution fix, never a "prefer left side" or "single hole" habit!
    candidate_group_handles: list[str] = []
    other_part_set: set[str] = set()
    src_p = Path(dxf_path).expanduser().resolve()
    if src_p.is_file() and (picked or confirmed):
        try:
            topo = detect_hole_groups_and_propose_scope(
                src_p,
                picked_handles=picked or confirmed,
                prompt_text=original_prompt,
            )
            candidate_group_handles = list(topo.get("candidate_group_handles") or [])
            other_part_set = set(topo.get("other_part_hole_handles") or [])
        except Exception:
            pass

    cross_part_removed = sorted(h for h in removed if h in other_part_set)
    correction_category: Literal["none", "cross_part_attribution_fix", "within_part_scope_choice"]
    if adjustments == 0:
        correction_category = "none"
    elif cross_part_removed and set(removed) == set(cross_part_removed):
        correction_category = "cross_part_attribution_fix"
    else:
        correction_category = "within_part_scope_choice"

    scope_cls = classify_feedback_scope(original_prompt)
    recorded_pref_ids: list[str] = []
    persisted_project_habit = False

    # Only persist to `.cad-memory/project-preferences.json` when user explicitly states a project convention
    # AND the turn is not merely deselecting another part's holes (`cross_part_attribution_fix`).
    if (
        preference_memory_path is not None
        and scope_cls["scope"] == "project"
        and correction_category != "cross_part_attribution_fix"
    ):
        teach_rep = teach_preferences_with_scope_report(
            preference_memory_path,
            original_prompt,
            part_family=part_family or "flange",
            source_drawing=src_p.name,
        )
        persisted_project_habit = bool(teach_rep["persisted_to_project_memory"])
        recorded_pref_ids = [e.pref_id for e in teach_rep["entries"]]

    decision_scope: Literal["single_drawing", "project"] = (
        "project" if persisted_project_habit else "single_drawing"
    )
    feedback_id = f"sfb-{datetime.now(timezone.utc).strftime('%y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
    entry: dict[str, Any] = {
        "schema": "cad-selection-feedback/v1",
        "feedback_id": feedback_id,
        "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "task_id": task_id,
        "dxf_path": str(src_p),
        "baseline_sha256": baseline_sha256,
        "part_family": part_family,
        "original_prompt": original_prompt,
        "picked_handles": picked,
        "candidate_group_handles": candidate_group_handles,
        "proposed_handles": proposed,
        "confirmed_handles": confirmed,
        "added_handles": added,
        "removed_handles": removed,
        "cross_part_removed_handles": cross_part_removed,
        "correction_category": correction_category,
        "manual_adjustment_count": adjustments,
        "first_try_exact": first_try_exact,
        "decision_scope": decision_scope,
        "persisted_project_habit": persisted_project_habit,
        "recorded_pref_ids": recorded_pref_ids,
        "undone": False,
        "undone_at": None,
    }
    with get_path_rlock(ledger_path):
        rows = read_selection_feedback_ledger(ledger_path)
        rows.append(entry)
        _write_selection_feedback_ledger(ledger_path, rows)
    return entry


def mark_selection_feedback_undone(
    ledger_path: Path | str,
    *,
    feedback_id: str | None = None,
    task_id: str | None = None,
    preference_memory_path: Path | str | None = None,
) -> dict[str, Any]:
    """Mark a selection feedback record as `undone=True` and downgrade any preference taught in that undone turn."""
    with get_path_rlock(ledger_path):
        rows = read_selection_feedback_ledger(ledger_path)
        if not rows:
            raise KeyError("selection feedback ledger is empty")

        target: dict[str, Any] | None = None
        for row in reversed(rows):
            if feedback_id and row.get("feedback_id") == feedback_id:
                target = row
                break
            if task_id and row.get("task_id") == task_id:
                target = row
                break
        if target is None and feedback_id is None and task_id is None:
            target = rows[-1]
        if target is None:
            raise KeyError(f"selection feedback entry not found (feedback_id={feedback_id!r}, task_id={task_id!r})")

        target["undone"] = True
        target["undone_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _write_selection_feedback_ledger(ledger_path, rows)
        recorded_pref_ids_copy = list(target.get("recorded_pref_ids") or [])
        target_snapshot = dict(target)

    downgraded_prefs: list[str] = []
    if preference_memory_path is not None and recorded_pref_ids_copy:
        from cad_skill_core.standards.preference_memory import set_preference_status

        mem_p = Path(preference_memory_path).expanduser().resolve()
        if mem_p.is_file():
            for pid in recorded_pref_ids_copy:
                try:
                    set_preference_status(mem_p, pid, "candidate")
                    downgraded_prefs.append(pid)
                except KeyError:
                    pass

    return {
        "status": "marked_undone",
        "feedback_id": target_snapshot["feedback_id"],
        "task_id": target_snapshot.get("task_id"),
        "undone": True,
        "downgraded_pref_ids": downgraded_prefs,
        "entry": target_snapshot,
    }
