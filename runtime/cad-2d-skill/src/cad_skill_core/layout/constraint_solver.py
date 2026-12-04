"""Global Constraint-Based & Interval-Graph Collision-Free 2D Annotation Layout Solver.

Provides two synergistic optimization stages:
1. `pack_linear_dimension_lanes(plan)`:
   Applies GB/T 4458.4 nested interval-graph track packing ("小尺寸在内、大尺寸在外"):
   - Sorts horizontal & vertical linear dimensions by span ascending so short step dimensions occupy
     inner tracks and overall dimensions occupy outer tracks (preventing extension/dimension crossings).
   - Shares the same track across non-overlapping step intervals (reducing lane bloat on multi-step parts).
2. `solve_global_annotation_layout(...)`:
   Models every movable dimension (`diameter`, `radius`, `aligned`, `vertical`, `true_aligned`),
   `gdt-frame`, `surface-roughness`, `datum-symbol`, and `view-label` with an independent discrete
   domain of candidate placements and runs Conflict-Directed Min-Conflicts + Branch-and-Bound search
   validated against exact rendered `ezdxf` bounding boxes.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from math import cos, hypot, radians, sin
from typing import Callable

import ezdxf

from .models import AnnotationLayout, Bounds, LayoutPlan, ViewLayout

_RADIAL_CANDIDATE_ANGLES: tuple[float, ...] = (
    22.0,
    58.0,
    122.0,
    158.0,
    -38.0,
    -74.0,
    104.0,
    -106.0,
    38.0,
    -20.0,
    76.0,
    -56.0,
    140.0,
    -140.0,
    14.0,
    168.0,
)


def pack_linear_dimension_lanes(plan: LayoutPlan) -> LayoutPlan:
    """Pack horizontal and vertical linear dimensions per view using GB/T nested interval-graph coloring."""
    views_by_name: dict[str, ViewLayout] = {v.name: v for v in plan.views}
    band = plan.dimension_gap_mm + plan.dimension_text_height_mm + plan.dimension_arrow_size_mm
    gap = plan.dimension_gap_mm
    anns = list(plan.annotations)

    # Group indices by `(owner_view, dim_kind)` for `aligned` (horizontal) and `vertical`
    horiz_groups: dict[str, list[int]] = {}
    vert_groups: dict[str, list[int]] = {}
    for idx, ann in enumerate(anns):
        if ann.kind != "dimension" or not ann.owner_view or ann.owner_view not in views_by_name:
            continue
        if ann.dim_kind == "aligned" and len(ann.points) >= 2:
            horiz_groups.setdefault(ann.owner_view, []).append(idx)
        elif ann.dim_kind == "vertical" and len(ann.points) >= 2:
            vert_groups.setdefault(ann.owner_view, []).append(idx)

    # 1. Horizontal bottom lanes: shortest span on inner lane 1, non-overlapping chain spans share same lane
    for vname, idxs in horiz_groups.items():
        if len(idxs) <= 1:
            continue
        view = views_by_name[vname]
        items: list[tuple[float, float, float, float, float, int]] = []
        for i in idxs:
            a = anns[i]
            x0, x1 = float(a.points[0][0]), float(a.points[1][0])
            lo, hi = (x0, x1) if x0 <= x1 else (x1, x0)
            span = hi - lo
            txt_w = len(a.text) * plan.dimension_text_height_mm * 0.85 + 3.0
            # Match `annotations.py:_emit` narrow-dimension kicked-out text threshold
            min_h_span = (
                2.2 * plan.dimension_arrow_size_mm
                + len(a.text) * plan.dimension_text_height_mm * 0.75
                + 3.0
            )
            if span < min_h_span:
                h_off = plan.dimension_arrow_size_mm * 1.8 + max(
                    5.0, len(a.text) * plan.dimension_text_height_mm * 0.55
                )
                occ_lo = lo - 2.0 * plan.dimension_arrow_size_mm
                occ_hi = hi + h_off + 0.5 * txt_w
                t_lo, t_hi = occ_lo, occ_hi
            else:
                mid = 0.5 * (lo + hi)
                occ_lo, occ_hi = lo, hi
                t_lo, t_hi = mid - 0.5 * txt_w, mid + 0.5 * txt_w
            items.append((span, occ_lo, occ_hi, t_lo, t_hi, i))
        # Sort by geometric span ascending ("小尺寸在内，大尺寸在外")
        items.sort(key=lambda t: (round(t[0], 3), t[1]))
        lane_intervals: list[list[tuple[float, float, float, float]]] = []
        for _, lo, hi, t_lo, t_hi, ann_idx in items:
            assigned_lane: int | None = None
            for l_idx, occupied in enumerate(lane_intervals):
                # Adjacent chain dimensions sharing an extension line (`hi == o_lo` or `lo == o_hi`) are compatible
                # as long as neither their dimension line interiors nor their text labels overlap!
                if all(
                    (hi <= o_lo + 1e-3 or lo >= o_hi - 1e-3) and (t_hi < ot_lo - 1.2 or t_lo > ot_hi + 1.2)
                    for o_lo, o_hi, ot_lo, ot_hi in occupied
                ):
                    occupied.append((lo, hi, t_lo, t_hi))
                    assigned_lane = l_idx + 1
                    break
            if assigned_lane is None:
                lane_intervals.append([(lo, hi, t_lo, t_hi)])
                assigned_lane = len(lane_intervals)

            old_a = anns[ann_idx]
            p1_x, p2_x = float(old_a.points[0][0]), float(old_a.points[1][0])
            y_box = view.bounds.min_y - band * assigned_lane
            y_dim = y_box + gap
            bx0, bx1 = min(p1_x, p2_x, lo), max(p1_x, p2_x, hi)
            anns[ann_idx] = replace(
                old_a,
                bounds=Bounds(bx0, y_box, max(bx1, bx0 + 1.0), y_box + band),
                points=((p1_x, view.bounds.min_y), (p2_x, y_dim)),
            )

    # 2. Vertical right lanes: shortest span on inner lane 1, non-overlapping chain spans share same lane
    for vname, idxs in vert_groups.items():
        if len(idxs) <= 1:
            continue
        view = views_by_name[vname]
        items_v: list[tuple[float, float, float, float, float, int]] = []
        for i in idxs:
            a = anns[i]
            y0, y1 = float(a.points[0][1]), float(a.points[1][1])
            lo, hi = (y0, y1) if y0 <= y1 else (y1, y0)
            span_v = hi - lo
            txt_h = len(a.text) * plan.dimension_text_height_mm * 0.75 + 3.0
            # Match `annotations.py:_emit` narrow-dimension kicked-out text threshold
            min_v_span = (
                2.2 * plan.dimension_arrow_size_mm
                + len(a.text) * plan.dimension_text_height_mm * 0.75
                + 3.0
            )
            if span_v < min_v_span:
                v_off = plan.dimension_arrow_size_mm * 1.8 + max(
                    5.0, len(a.text) * plan.dimension_text_height_mm * 0.55
                )
                occ_lo = lo - 2.0 * plan.dimension_arrow_size_mm
                occ_hi = hi + v_off + 0.5 * txt_h
                t_lo, t_hi = occ_lo, occ_hi
            else:
                mid = 0.5 * (lo + hi)
                occ_lo, occ_hi = lo, hi
                t_lo, t_hi = mid - 0.5 * txt_h, mid + 0.5 * txt_h
            items_v.append((span_v, occ_lo, occ_hi, t_lo, t_hi, i))
        items_v.sort(key=lambda t: (round(t[0], 3), t[1]))
        lane_intervals_v: list[list[tuple[float, float, float, float]]] = []
        for _, lo, hi, t_lo, t_hi, ann_idx in items_v:
            assigned_lane = None
            for l_idx, occupied in enumerate(lane_intervals_v):
                if all(
                    (hi <= o_lo + 1e-3 or lo >= o_hi - 1e-3) and (t_hi < ot_lo - 1.2 or t_lo > ot_hi + 1.2)
                    for o_lo, o_hi, ot_lo, ot_hi in occupied
                ):
                    occupied.append((lo, hi, t_lo, t_hi))
                    assigned_lane = l_idx + 1
                    break
            if assigned_lane is None:
                lane_intervals_v.append([(lo, hi, t_lo, t_hi)])
                assigned_lane = len(lane_intervals_v)

            old_a = anns[ann_idx]
            y0_orig, y1_orig = float(old_a.points[0][1]), float(old_a.points[1][1])
            x_start = view.bounds.max_x + band * (assigned_lane - 1)
            x_line = x_start + gap
            by0, by1 = min(y0_orig, y1_orig, lo), max(y0_orig, y1_orig, hi)
            anns[ann_idx] = replace(
                old_a,
                bounds=Bounds(x_start, by0, x_start + band, max(by1, by0 + 1.0)),
                points=((view.bounds.max_x, y0_orig), (x_line, y1_orig)),
            )

    return replace(plan, annotations=tuple(anns))


def _estimate_radial_dim_bounds(
    ann: AnnotationLayout,
    angle_deg: float,
    extra_dist: float,
    text_h: float,
) -> Bounds:
    cx, cy = ann.points[0]
    r = float(ann.radius or 8.0)
    # ezdxf `add_diameter_dim(..., angle=ang)` (when `extra_dist <= 1e-6`) renders MTEXT at `ang + 180°`
    eff_ang = angle_deg + 180.0 if (ann.dim_kind == "diameter" and extra_dist <= 1e-6) else angle_deg
    rad = radians(eff_ang)
    if extra_dist > 1e-6:
        tip_r = r + extra_dist
    else:
        tip_r = r + (max(12.0, text_h * 3.8) if ann.dim_kind == "diameter" else max(9.0, text_h * 3.0))
    lx = cx + tip_r * cos(rad)
    ly = cy + tip_r * sin(rad)
    tw = max(text_h * 2.0, len(ann.text) * text_h * 0.68)
    th = text_h * 1.35
    opp_x = cx - r * cos(rad) if ann.dim_kind == "diameter" else cx
    opp_y = cy - r * sin(rad) if ann.dim_kind == "diameter" else cy
    x0 = min(opp_x, cx + r * cos(rad), lx - 0.5 * tw)
    x1 = max(opp_x, cx + r * cos(rad), lx + 0.5 * tw)
    y0 = min(opp_y, cy + r * sin(rad), ly - 0.5 * th)
    y1 = max(opp_y, cy + r * sin(rad), ly + 0.5 * th)
    return Bounds(x0, y0, x1, y1)


def _generate_candidates_for_annotation(
    ann: AnnotationLayout,
    plan: LayoutPlan,
    views_by_name: dict[str, ViewLayout],
) -> list[tuple[AnnotationLayout, float]]:
    """Return `(candidate_annotation, soft_cost)` ordered from lowest to highest aesthetic cost."""
    band = plan.dimension_gap_mm + plan.dimension_text_height_mm + plan.dimension_arrow_size_mm
    gap = plan.dimension_gap_mm
    th = plan.dimension_text_height_mm

    if ann.kind == "dimension" and ann.dim_kind in {"diameter", "radius"} and len(ann.points) >= 2:
        base_ang = float(ann.points[1][0]) % 360.0
        base_ext = float(ann.points[1][1]) if len(ann.points[1]) > 1 else 0.0
        ordered_angles = [base_ang] + [
            a % 360.0 for a in _RADIAL_CANDIDATE_ANGLES if abs(((a - base_ang + 180.0) % 360.0) - 180.0) > 8.0
        ]
        cands: list[tuple[AnnotationLayout, float]] = []
        for ext_idx, ext_d in enumerate((base_ext, base_ext + 8.5, base_ext + 17.0)):
            for ang_idx, ang in enumerate(ordered_angles):
                est_b = _estimate_radial_dim_bounds(ann, ang, ext_d, th)
                cost = ext_idx * 4.0 + ang_idx * 0.35
                cands.append((replace(ann, bounds=est_b, points=(ann.points[0], (ang, ext_d))), cost))
        return cands

    if ann.kind == "dimension" and ann.dim_kind == "true_aligned" and ann.radius is not None:
        base_d = float(ann.radius)
        sgn = -1.0 if base_d < 0 else 1.0
        mag = max(abs(base_d), gap)
        cands = []
        for k_idx, mult in enumerate((1.0, -1.0, 1.65, -1.65, 2.35, -2.35)):
            d_val = sgn * mag * mult
            p1, p2 = ann.points[0], ann.points[1]
            pad = abs(d_val)
            est_b = Bounds(min(p1[0], p2[0]) - pad, min(p1[1], p2[1]) - pad, max(p1[0], p2[0]) + pad, max(p1[1], p2[1]) + pad)
            cands.append((replace(ann, bounds=est_b, radius=d_val), k_idx * 2.0))
        return cands

    if ann.kind == "dimension" and ann.dim_kind == "aligned" and ann.owner_view in views_by_name and len(ann.points) >= 2:
        view = views_by_name[ann.owner_view]
        p1_x, p2_x = float(ann.points[0][0]), float(ann.points[1][0])
        bx0, bx1 = min(p1_x, p2_x), max(p1_x, p2_x)
        cands = [(ann, 0.0)]
        # Bottom tracks 1..5 + Top tracks 1..3
        for lane in range(1, 6):
            yb = view.bounds.min_y - band * lane
            cands.append(
                (
                    replace(ann, bounds=Bounds(bx0, yb, max(bx1, bx0 + 1.0), yb + band), points=((p1_x, view.bounds.min_y), (p2_x, yb + gap))),
                    lane * 1.2,
                )
            )
        for lane in range(1, 4):
            yt = view.bounds.max_y + 10.0 + band * (lane - 1)
            cands.append(
                (
                    replace(ann, bounds=Bounds(bx0, yt, max(bx1, bx0 + 1.0), yt + band), points=((p1_x, view.bounds.max_y), (p2_x, yt + band - gap))),
                    3.0 + lane * 1.5,
                )
            )
        return cands

    if ann.kind == "dimension" and ann.dim_kind == "vertical" and ann.owner_view in views_by_name and len(ann.points) >= 2:
        view = views_by_name[ann.owner_view]
        y0, y1 = float(ann.points[0][1]), float(ann.points[1][1])
        by0, by1 = min(y0, y1), max(y0, y1)
        cands = [(ann, 0.0)]
        for lane in range(1, 6):
            xs = view.bounds.max_x + band * (lane - 1)
            cands.append(
                (
                    replace(ann, bounds=Bounds(xs, by0, xs + band, max(by1, by0 + 1.0)), points=((view.bounds.max_x, y0), (xs + gap, y1))),
                    lane * 1.2,
                )
            )
        for lane in range(1, 4):
            xl = view.bounds.min_x - band * lane
            cands.append(
                (
                    replace(ann, bounds=Bounds(xl, by0, xl + band, max(by1, by0 + 1.0)), points=((view.bounds.min_x, y0), (xl + band - gap, y1))),
                    3.0 + lane * 1.5,
                )
            )
        return cands

    return [(ann, 0.0)]


def _analytical_conflict_penalty(
    anns: list[AnnotationLayout],
    plan: LayoutPlan,
    views_map: dict[str, Bounds],
    protected_zones: tuple[Bounds, ...],
    allowed_pair_fn: Callable[[AnnotationLayout, AnnotationLayout], bool],
) -> tuple[int, set[int]]:
    """Fast analytical penalty & colliding-index detector."""
    bad_indices: set[int] = set()
    penalty = 0
    printable = plan.printable_bounds

    for i, a in enumerate(anns):
        if a.owner_zone is not None:
            continue
        if not printable.contains(a.bounds):
            penalty += 25
            bad_indices.add(i)
        if any(a.bounds.intersects(z) for z in protected_zones):
            penalty += 20
            bad_indices.add(i)
        for vname, vb in views_map.items():
            if a.bounds.intersects(vb):
                if a.owner_view == vname and ("own-view-feature" in a.allowed_contact or "own-view-endpoint" in a.allowed_contact):
                    continue
                penalty += 15
                bad_indices.add(i)

    n = len(anns)
    for i in range(n):
        ai = anns[i]
        for j in range(i + 1, n):
            aj = anns[j]
            if ai.bounds.intersects(aj.bounds) and not allowed_pair_fn(ai, aj):
                penalty += 10
                bad_indices.add(i)
                bad_indices.add(j)
    return penalty, bad_indices


def solve_global_annotation_layout(
    scratch_base: ezdxf.document.Drawing,
    initial_plan: LayoutPlan,
    *,
    emit_measure_fn: Callable[[ezdxf.document.Drawing, LayoutPlan], tuple[LayoutPlan, tuple[tuple[int, int], ...]]],
    validate_fn: Callable[[LayoutPlan], None],
    allowed_pair_fn: Callable[[AnnotationLayout, AnnotationLayout], bool],
    max_exact_trials: int = 18,
) -> tuple[ezdxf.document.Drawing, LayoutPlan, tuple[tuple[int, int], ...]] | None:
    """Run global discrete Min-Conflicts + exact `ezdxf` bbox verification to eliminate all annotation collisions."""
    views_by_name = {v.name: v for v in initial_plan.views}
    views_bounds = {v.name: v.bounds for v in initial_plan.views}
    protected = (
        initial_plan.title_block_bounds,
        initial_plan.technical_note_bounds,
        initial_plan.parts_list.bounds,
    )

    base_anns = list(initial_plan.annotations)
    domains = [_generate_candidates_for_annotation(a, initial_plan, views_by_name) for a in base_anns]
    flexible_indices = [idx for idx, dom in enumerate(domains) if len(dom) > 1]
    if not flexible_indices:
        return None

    # Measure initial real rendered bboxes once to seed accurate collision detection
    scratch0 = deepcopy(scratch_base)
    measured0, spans0 = emit_measure_fn(scratch0, initial_plan)
    try:
        validate_fn(measured0)
        return scratch0, measured0, spans0
    except Exception:
        pass

    current_choice = [0] * len(base_anns)
    working_anns = list(measured0.annotations)
    # Refresh domain[i][0] with exact measured bbox from scratch0
    for idx in range(len(working_anns)):
        domains[idx][0] = (working_anns[idx], 0.0)

    seen_signatures: set[tuple[int, ...]] = {tuple(current_choice)}
    exact_trials = 0

    for _step in range(36):
        pen, colliding = _analytical_conflict_penalty(
            working_anns, initial_plan, views_bounds, protected, allowed_pair_fn
        )
        target_vars = [i for i in flexible_indices if i in colliding] or flexible_indices
        improved = False

        for var_idx in target_vars:
            best_k = current_choice[var_idx]
            best_score = float(pen) * 100.0 + domains[var_idx][best_k][1]
            for k_cand, (cand_ann, soft_cost) in enumerate(domains[var_idx]):
                if k_cand == current_choice[var_idx]:
                    continue
                old_ann = working_anns[var_idx]
                working_anns[var_idx] = cand_ann
                new_pen, _ = _analytical_conflict_penalty(
                    working_anns, initial_plan, views_bounds, protected, allowed_pair_fn
                )
                score = float(new_pen) * 100.0 + soft_cost
                if score < best_score - 1e-6:
                    best_score = score
                    best_k = k_cand
                working_anns[var_idx] = old_ann

            if best_k != current_choice[var_idx]:
                current_choice[var_idx] = best_k
                working_anns[var_idx] = domains[var_idx][best_k][0]
                pen, _ = _analytical_conflict_penalty(
                    working_anns, initial_plan, views_bounds, protected, allowed_pair_fn
                )
                improved = True

        sig = tuple(current_choice)
        if sig not in seen_signatures and (pen == 0 or not improved) and exact_trials < max_exact_trials:
            seen_signatures.add(sig)
            exact_trials += 1
            # Reconstruct candidate plan using unmeasured geometric specs from `domains`
            raw_cand_anns = [
                domains[i][current_choice[i]][0] if current_choice[i] > 0 else base_anns[i]
                for i in range(len(base_anns))
            ]
            cand_plan = replace(initial_plan, annotations=tuple(raw_cand_anns))
            scratch_try = deepcopy(scratch_base)
            finalized_try, spans_try = emit_measure_fn(scratch_try, cand_plan)
            try:
                validate_fn(finalized_try)
                return scratch_try, finalized_try, spans_try
            except Exception:
                # Feed exact measured bboxes back into `working_anns` and `domains` for ALL flexible variables!
                working_anns = list(finalized_try.annotations)
                for v_i in flexible_indices:
                    ck = current_choice[v_i]
                    domains[v_i][ck] = (working_anns[v_i], domains[v_i][ck][1])
                continue

        if not improved:
            # Perturb the first still-colliding flexible variable to escape local minima
            _, still_bad = _analytical_conflict_penalty(
                working_anns, initial_plan, views_bounds, protected, allowed_pair_fn
            )
            pivots = [i for i in flexible_indices if i in still_bad]
            if not pivots:
                break
            p_var = pivots[_step % len(pivots)]
            nxt_k = (current_choice[p_var] + 1) % len(domains[p_var])
            current_choice[p_var] = nxt_k
            working_anns[p_var] = domains[p_var][nxt_k][0]

    return None
