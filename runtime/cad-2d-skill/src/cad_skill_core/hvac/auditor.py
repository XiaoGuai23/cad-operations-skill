"""Automated GB/T 50114-2010 quality, font, collision, and cross-sheet engineering logic auditor for HVAC CAD sets."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any

import ezdxf

from cad_skill_core.fonts.style_map import _font_covers_text, build_auto_style_font_map_for_doc

from .models import (
    HeatingNetworkModel,
    audit_model_pipe_hydraulics_and_balance,
    check_model_hydraulic_limits,
    plan_hvac_sheet_specs_for_model,
    validate_heating_network_model,
)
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

_ZH_FLOOR_TOKEN_MAP: dict[str, int] = {
    "首": 1,
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
    "十一": 11,
    "十二": 12,
}
_PLAN_SPAN_TITLE_RE = re.compile(
    r"(?P<a>十二|十一|[首一二三四五六七八九十]|\d+)\s*(?:层)?\s*[至～~—\-]\s*(?P<b>十二|十一|[首一二三四五六七八九十]|\d+)\s*层(?:供暖|采暖)?平面"
)
_PLAN_SINGLE_TITLE_RE = re.compile(
    r"(?<![至～~—\-0-9首一二三四五六七八九十])(?P<s>十二|十一|[首一二三四五六七八九十]|\d+)\s*层(?:供暖|采暖)?平面"
)
_PLAN_CALLOUT_DEST_FLOOR_RE = re.compile(
    r"(?:引上至|自)\s*(?P<r>十二|十一|[首一二三四五六七八九十]|\d+)\s*层"
)
_PLAN_NUMERIC_SPAN_RE = re.compile(r"(?<!\d)(?P<fa>\d+)\s*[～~—\-]\s*(?P<fb>\d+)F\s*[:：]")
_PLAN_NUMERIC_SINGLE_RE = re.compile(r"(?<![0-9～~—\-])(?P<fs>\d+)F\s*[:：]")


def _parse_floor_token(tok: str) -> int | None:
    s = str(tok or "").strip()
    if s in _ZH_FLOOR_TOKEN_MAP:
        return _ZH_FLOOR_TOKEN_MAP[s]
    if s.isdigit():
        v = int(s)
        return v if v >= 1 else None
    return None


def extract_dxf_claimed_floors(texts: Sequence[Mapping[str, Any]]) -> dict[str, list[int]]:
    """Independently read back floor numbers claimed in a reopened DXF's title block, headings, and callouts."""
    joined = "\n".join(str(t.get("text", "")) for t in texts)
    title_floors: set[int] = set()
    ref_floors: set[int] = set()

    span_spans: list[tuple[int, int]] = []
    for m_sp in _PLAN_SPAN_TITLE_RE.finditer(joined):
        fa = _parse_floor_token(m_sp.group("a"))
        fb = _parse_floor_token(m_sp.group("b"))
        if fa is not None and fb is not None:
            lo, hi = min(fa, fb), max(fa, fb)
            if hi - lo <= 60:
                title_floors.update(range(lo, hi + 1))
                span_spans.append(m_sp.span())

    for m_sg in _PLAN_SINGLE_TITLE_RE.finditer(joined):
        s_pos = m_sg.start()
        if any(a_i <= s_pos < b_i for a_i, b_i in span_spans):
            continue
        fs = _parse_floor_token(m_sg.group("s"))
        if fs is not None:
            title_floors.add(fs)

    for m_rf in _PLAN_CALLOUT_DEST_FLOOR_RE.finditer(joined):
        fr = _parse_floor_token(m_rf.group("r"))
        if fr is not None:
            ref_floors.add(fr)

    for m_ns in _PLAN_NUMERIC_SPAN_RE.finditer(joined):
        na, nb = int(m_ns.group("fa")), int(m_ns.group("fb"))
        lo, hi = min(na, nb), max(na, nb)
        if 1 <= lo and hi - lo <= 60:
            title_floors.update(range(lo, hi + 1))

    if not title_floors:
        for m_nf in _PLAN_NUMERIC_SINGLE_RE.finditer(joined):
            nf = int(m_nf.group("fs"))
            if 1 <= nf <= 60:
                title_floors.add(nf)

    return {
        "title_floors": sorted(title_floors),
        "reference_floors": sorted(ref_floors),
        "all_claimed_floors": sorted(title_floors | ref_floors),
    }


def _infer_hvac_sheet_role(doc: ezdxf.document.Drawing, path: Path, joined_text: str) -> str:
    stem = path.name
    # 1. Semantic non-plan sheet types MUST take precedence over `暖施-03/04/05` sequence numbers
    if "轴测" in stem or "系统轴测图说明" in joined_text or "供暖系统轴测图" in joined_text:
        return "axonometric"
    if (
        "设备材料表" in stem
        or "设计说明及设备材料表" in stem
        or "主要设备及材料汇总表" in joined_text
        or "主要设计参数汇总表" in joined_text
    ):
        return "notes_schedule"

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

    if "首层供暖平面" in stem or "首层供暖平面" in joined_text or "暖施-01" in stem:
        return "plan_1f"
    if "至" in stem and "供暖平面" in stem:
        return "plan_2_4f"
    if "标准层供暖平面" in stem or "二至四层供暖平面" in joined_text:
        return "plan_2_4f"
    if "供暖平面" in stem or "供暖平面" in joined_text:
        has_supp = any(
            e.is_alive and str(e.dxf.get("layer", "")).upper() == "HVAC-PIPE-SUPP" and e.dxftype() in {"LINE", "LWPOLYLINE"}
            for e in doc.modelspace()
        )
        return "plan_5f" if has_supp else "plan_2_4f"
    if "暖施-02" in stem:
        return "plan_2_4f"
    if "暖施-03" in stem:
        return "plan_5f"
    if "暖施-04" in stem:
        return "axonometric"
    if "暖施-05" in stem:
        return "notes_schedule"
    return "general"


def collect_hvac_sheets_in_dir(
    dxf_dir: Path,
    model: HeatingNetworkModel | None = None,
) -> dict[str, Path]:
    """Collect HVAC sheet DXFs in `dxf_dir` aligned to `model`'s dynamic sheet plan plus any extra/stale DXF sheets."""
    d_dir = Path(dxf_dir).expanduser().resolve(strict=True)
    all_dxfs = sorted(p for p in d_dir.iterdir() if p.is_file() and p.suffix.casefold() == ".dxf")
    if not all_dxfs:
        return {}

    sheet_map: dict[str, Path] = {}
    claimed_paths: set[Path] = set()

    if model is not None:
        planned = plan_hvac_sheet_specs_for_model(model)
        for spec in planned:
            sk = str(spec["sheet_key"])
            dwg_no = str(spec["drawing_no"])
            exact_p = d_dir / str(spec["filename"])
            if exact_p in all_dxfs:
                sheet_map[sk] = exact_p
                claimed_paths.add(exact_p)
                continue
            prefix_hits = [p for p in all_dxfs if p not in claimed_paths and p.name.startswith(dwg_no)]
            if prefix_hits:
                sheet_map[sk] = prefix_hits[0]
                claimed_paths.add(prefix_hits[0])
        for rem_p in all_dxfs:
            if rem_p not in claimed_paths and rem_p.name.startswith("暖施-"):
                sheet_map[f"extra_{rem_p.stem}"] = rem_p
        return sheet_map

    for k_name, prefix in (
        ("plan_1f", "暖施-01"),
        ("plan_2_4f", "暖施-02"),
        ("plan_5f", "暖施-03"),
        ("axonometric", "暖施-04"),
        ("notes_schedule", "暖施-05"),
    ):
        matches = [p for p in all_dxfs if p not in claimed_paths and p.name.startswith(prefix)]
        if matches:
            sheet_map[k_name] = matches[0]
            claimed_paths.add(matches[0])
    return sheet_map


def _polygon_signed_area_2d(pts: Sequence[tuple[float, float]]) -> float:
    n = len(pts)
    if n < 3:
        return 0.0
    acc = 0.0
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        acc += x1 * y2 - x2 * y1
    return 0.5 * acc


def _point_to_seg_dist_2d(
    px: float, py: float, ax: float, ay: float, bx: float, by: float
) -> float:
    dx, dy = bx - ax, by - ay
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq <= 1e-12:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg_len_sq))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _point_in_or_near_poly_2d(
    px: float, py: float, poly: Sequence[tuple[float, float]], tol: float = 1.5
) -> bool:
    n = len(poly)
    if n < 3:
        return False
    inside = False
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if _point_to_seg_dist_2d(px, py, x1, y1, x2, y2) <= tol:
            return True
        if (y1 > py) != (y2 > py):
            x_int = x1 + (py - y1) * (x2 - x1) / (y2 - y1)
            if px < x_int:
                inside = not inside
    return inside


def _extract_closed_radiator_polygon(ent: Any) -> list[tuple[float, float]] | None:
    dt = ent.dxftype()
    raw_pts: list[tuple[float, float]] = []
    is_closed = False
    if dt == "LWPOLYLINE":
        raw_pts = [(float(p[0]), float(p[1])) for p in ent.get_points("xy")]
        is_closed = bool(ent.closed)
    elif dt == "POLYLINE":
        if getattr(ent, "is_poly_face_mesh", False) or getattr(ent, "is_polygon_mesh", False):
            return None
        raw_pts = [(float(v.dxf.location.x), float(v.dxf.location.y)) for v in ent.vertices]
        is_closed = bool(ent.is_closed)
    else:
        return None
    if len(raw_pts) < 3:
        return None
    if not is_closed:
        if len(raw_pts) < 4 or math.hypot(raw_pts[-1][0] - raw_pts[0][0], raw_pts[-1][1] - raw_pts[0][1]) > 1e-2:
            return None
    dedup: list[tuple[float, float]] = []
    for pt in raw_pts:
        if not dedup or math.hypot(pt[0] - dedup[-1][0], pt[1] - dedup[-1][1]) > 1e-3:
            dedup.append(pt)
    if len(dedup) >= 2 and math.hypot(dedup[-1][0] - dedup[0][0], dedup[-1][1] - dedup[0][1]) <= 1e-2:
        dedup.pop()
    if len(dedup) < 3 or abs(_polygon_signed_area_2d(dedup)) <= 10.0:
        return None
    return dedup


def _is_closed_radiator_contour(ent: Any) -> bool:
    return _extract_closed_radiator_polygon(ent) is not None


def _reconstruct_closed_line_radiator_polygons(
    rad_lines: Sequence[tuple[float, float, float, float]],
    *,
    snap_tol: float = 1.5,
) -> list[list[tuple[float, float]]]:
    """Reconstruct closed convex 4-edge `LINE` radiator boxes at arbitrary rotation angles, ignoring disconnected fin lines."""
    if len(rad_lines) < 4:
        return []
    nodes: list[tuple[float, float]] = []

    def _node_id(x: float, y: float) -> int:
        for idx, (nx, ny) in enumerate(nodes):
            if math.hypot(x - nx, y - ny) <= snap_tol:
                return idx
        nodes.append((x, y))
        return len(nodes) - 1

    adj: dict[int, set[int]] = {}
    for x1, y1, x2, y2 in rad_lines:
        if math.hypot(x2 - x1, y2 - y1) <= 1.0:
            continue
        u = _node_id(float(x1), float(y1))
        v = _node_id(float(x2), float(y2))
        if u == v:
            continue
        adj.setdefault(u, set()).add(v)
        adj.setdefault(v, set()).add(u)

    polys: list[list[tuple[float, float]]] = []
    sorted_vertices = sorted(adj)
    for u0 in sorted_vertices:
        nbrs0 = [v for v in sorted(adj[u0]) if v > u0]
        for u1 in nbrs0:
            for u2 in sorted(adj[u1]):
                if u2 <= u0 or u2 == u1:
                    continue
                common_u3 = (adj[u2] & adj[u0]) - {u0, u1, u2}
                for u3 in sorted(common_u3):
                    if u3 <= u1:
                        continue
                    quad = [nodes[u0], nodes[u1], nodes[u2], nodes[u3]]
                    if abs(_polygon_signed_area_2d(quad)) <= 10.0:
                        continue
                    crosses: list[float] = []
                    for k in range(4):
                        ax, ay = quad[k]
                        bx, by = quad[(k + 1) % 4]
                        cx, cy = quad[(k + 2) % 4]
                        crosses.append((bx - ax) * (cy - by) - (by - ay) * (cx - bx))
                    if all(c > 1e-3 for c in crosses) or all(c < -1e-3 for c in crosses):
                        polys.append(quad)

    # Merge multi-bay subdivided radiator boxes sharing an internal partition edge with collinear side rails
    def _poly_edges_and_dir(poly: list[tuple[float, float]]) -> tuple[set[tuple[int, int]], tuple[float, float], float]:
        e_set: set[tuple[int, int]] = set()
        best_len = -1.0
        best_dir = (1.0, 0.0)
        m = len(poly)
        for k in range(m):
            pa, pb = poly[k], poly[(k + 1) % m]
            ia = _node_id(pa[0], pa[1])
            ib = _node_id(pb[0], pb[1])
            if ia != ib:
                e_set.add((min(ia, ib), max(ia, ib)))
            elen = math.hypot(pb[0] - pa[0], pb[1] - pa[1])
            if elen > best_len and elen > 1e-6:
                best_len = elen
                best_dir = ((pb[0] - pa[0]) / elen, (pb[1] - pa[1]) / elen)
        return e_set, best_dir, best_len

    def _convex_hull_pts(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
        uniq = sorted({(round(px, 4), round(py, 4)) for px, py in pts})
        if len(uniq) <= 2:
            return uniq

        def _crs(o: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
            return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

        lo: list[tuple[float, float]] = []
        for pt in uniq:
            while len(lo) >= 2 and _crs(lo[-2], lo[-1], pt) <= 1e-3:
                lo.pop()
            lo.append(pt)
        hi: list[tuple[float, float]] = []
        for pt in reversed(uniq):
            while len(hi) >= 2 and _crs(hi[-2], hi[-1], pt) <= 1e-3:
                hi.pop()
            hi.append(pt)
        return lo[:-1] + hi[:-1]

    merged = list(polys)
    changed = True
    while changed and len(merged) >= 2:
        changed = False
        n_m = len(merged)
        for i in range(n_m):
            ei, di, _ = _poly_edges_and_dir(merged[i])
            for j in range(i + 1, n_m):
                ej, dj, _ = _poly_edges_and_dir(merged[j])
                shared = ei & ej
                if not shared:
                    continue
                # Rails of adjacent radiator bays must be parallel (collinear) or share a short partition edge
                se0 = next(iter(shared))
                sp1, sp2 = nodes[se0[0]], nodes[se0[1]]
                slen = math.hypot(sp2[0] - sp1[0], sp2[1] - sp1[1])
                if slen <= 1e-6:
                    continue
                sux, suy = (sp2[0] - sp1[0]) / slen, (sp2[1] - sp1[1]) / slen
                # Check that non-shared rails incident to the partition edge are perpendicular/collinear across bays
                hull_ij = _convex_hull_pts(merged[i] + merged[j])
                if len(hull_ij) < 3:
                    continue
                max_span = max(
                    math.hypot(pa[0] - pb[0], pa[1] - pb[1]) for pa in hull_ij for pb in hull_ij
                )
                area_sum = abs(_polygon_signed_area_2d(merged[i])) + abs(_polygon_signed_area_2d(merged[j]))
                area_hull = abs(_polygon_signed_area_2d(hull_ij))
                # True collinear multi-bay radiator: hull area equals sum of bay areas (rectangular strip, no L-shape gap!)
                if max_span <= 4500.0 and area_hull <= 1.03 * area_sum and (
                    abs(di[0] * dj[1] - di[1] * dj[0]) <= 0.15 or abs(di[0] * sux + di[1] * suy) <= 0.15
                ):
                    merged[i] = hull_ij
                    merged.pop(j)
                    changed = True
                    break
            if changed:
                break
    return merged


def _deduplicate_nested_radiator_polygons(
    polys: Sequence[Sequence[tuple[float, float]]],
    *,
    tol: float = 1.5,
) -> list[list[tuple[float, float]]]:
    """Sort candidate radiator contours largest-first and suppress inner/duplicate contours nested inside an outer radiator box."""
    ordered = sorted(
        [list(p) for p in polys if len(p) >= 3],
        key=lambda p: abs(_polygon_signed_area_2d(p)),
        reverse=True,
    )
    accepted: list[list[tuple[float, float]]] = []
    for cand in ordered:
        cx = sum(pt[0] for pt in cand) / len(cand)
        cy = sum(pt[1] for pt in cand) / len(cand)
        is_nested = False
        for outer in accepted:
            if _point_in_or_near_poly_2d(cx, cy, outer, tol=tol) and all(
                _point_in_or_near_poly_2d(vx, vy, outer, tol=tol) for vx, vy in cand
            ):
                is_nested = True
                break
        if not is_nested:
            accepted.append(cand)
    return accepted


def _count_closed_line_radiator_boxes(rad_lines: Sequence[tuple[float, float, float, float]]) -> int:
    """Count closed 4-edge `LINE` radiator boxes at any orientation, ignoring disconnected fin lines and nested inner boxes."""
    return len(_deduplicate_nested_radiator_polygons(_reconstruct_closed_line_radiator_polygons(rad_lines)))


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
    rad_insert_count = 0
    rad_poly_candidates: list[list[tuple[float, float]]] = []
    rad_fallback_lines: list[tuple[float, float, float, float]] = []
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
        elif lyr in {"HVAC-BRANCH-SUPP", "HVAC-BRANCH-RETN", "H-BRANCH"} and dt in {"LINE", "LWPOLYLINE", "POLYLINE"}:
            counts["branch_pipes"] += 1
        elif lyr in {"HVAC-RISER-SUPP", "H-RISER-SUPP"} and dt in {"CIRCLE", "LINE", "LWPOLYLINE"}:
            counts["supply_risers"] += 1
        elif lyr in {"HVAC-RISER-RETN", "H-RISER-RETN"} and dt in {"CIRCLE", "LINE", "LWPOLYLINE"}:
            counts["return_risers"] += 1
        elif lyr in {"H-RISER", "HVAC-RISER", "RISER"} and dt in {"CIRCLE", "LINE", "LWPOLYLINE"}:
            counts["supply_risers"] += 1
            counts["return_risers"] += 1
        elif lyr in {"HVAC-RADIATOR", "H-RADIATOR"}:
            if dt == "INSERT":
                rad_insert_count += 1
            elif dt in {"LWPOLYLINE", "POLYLINE"}:
                poly_pts = _extract_closed_radiator_polygon(ent)
                if poly_pts is not None:
                    rad_poly_candidates.append(poly_pts)
            elif dt == "LINE":
                rad_fallback_lines.append(
                    (float(ent.dxf.start.x), float(ent.dxf.start.y), float(ent.dxf.end.x), float(ent.dxf.end.y))
                )
        elif dt == "INSERT" and "RADIATOR" in str(ent.dxf.get("name", "") or "").upper():
            rad_insert_count += 1
        elif lyr in {"HVAC-VALVE", "HVAC-EQUIP"} and dt in {"INSERT", "LWPOLYLINE", "POLYLINE", "CIRCLE"}:
            counts["valves_and_equip"] += 1
        elif lyr in {"FRAME", "THIN"} and dt in {"LINE", "LWPOLYLINE", "POLYLINE"}:
            counts["table_and_frame_lines"] += 1
    if rad_fallback_lines:
        rad_poly_candidates.extend(_reconstruct_closed_line_radiator_polygons(rad_fallback_lines))
    counts["radiators"] = rad_insert_count + len(_deduplicate_nested_radiator_polygons(rad_poly_candidates))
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
            px, py = (
                (float(ap.x), float(ap.y))
                if (ap is not None and (halign != 0 or valign != 0))
                else (float(ins.x), float(ins.y))
            )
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
                    "dxftype": "TEXT",
                }
            )
        elif dt == "MTEXT":
            txt = str(ent.plain_text() if hasattr(ent, "plain_text") else (ent.text or ""))
            ins = ent.dxf.get("insert", (0.0, 0.0, 0.0))
            att_pt = int(ent.dxf.get("attachment_point", 1))
            if att_pt == 5:
                align_mode = "MIDDLE_CENTER"
            elif att_pt in {2, 8}:
                align_mode = "CENTER"
            elif att_pt in {3, 6, 9}:
                align_mode = "RIGHT"
            else:
                align_mode = "LEFT"
            items.append(
                {
                    "handle": str(ent.dxf.handle),
                    "layer": str(ent.dxf.get("layer", "0")),
                    "style": str(ent.dxf.get("style", "Standard")),
                    "text": txt,
                    "x": float(ins.x),
                    "y": float(ins.y),
                    "height": float(ent.dxf.get("char_height", 2.5)),
                    "rotation": float(ent.dxf.get("rotation", 0.0)),
                    "align": align_mode,
                    "dxftype": "MTEXT",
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
                        "dxftype": "ATTRIB",
                    }
                )
            bname_up = str(ent.dxf.get("name", "") or "").upper()
            if not bname_up.startswith("HVAC_"):
                try:
                    for v_idx, ve in enumerate(ent.virtual_entities()):
                        if v_idx >= 1500:
                            break
                        vdt = ve.dxftype()
                        if vdt == "TEXT":
                            try:
                                vins = ve.ocs().to_wcs(ve.dxf.get("insert", (0.0, 0.0, 0.0)))
                            except Exception:
                                vins = ve.dxf.get("insert", (0.0, 0.0, 0.0))
                            items.append(
                                {
                                    "handle": f"{ent.dxf.handle}:V{v_idx}",
                                    "layer": str(ve.dxf.get("layer", "0")),
                                    "style": str(ve.dxf.get("style", "Standard")),
                                    "text": str(ve.dxf.get("text", "") or ""),
                                    "x": float(vins.x),
                                    "y": float(vins.y),
                                    "height": float(ve.dxf.get("height", 2.5)),
                                    "rotation": float(ve.dxf.get("rotation", 0.0)),
                                    "align": "LEFT",
                                    "dxftype": "TEXT",
                                }
                            )
                        elif vdt == "MTEXT":
                            vins = ve.dxf.get("insert", (0.0, 0.0, 0.0))
                            vtxt = str(ve.plain_text() if hasattr(ve, "plain_text") else (ve.text or ""))
                            items.append(
                                {
                                    "handle": f"{ent.dxf.handle}:V{v_idx}",
                                    "layer": str(ve.dxf.get("layer", "0")),
                                    "style": str(ve.dxf.get("style", "Standard")),
                                    "text": vtxt,
                                    "x": float(vins.x),
                                    "y": float(vins.y),
                                    "height": float(ve.dxf.get("char_height", 2.5)),
                                    "rotation": float(ve.dxf.get("rotation", 0.0)),
                                    "align": "LEFT",
                                    "dxftype": "MTEXT",
                                }
                            )
                except Exception:
                    pass
    return items


def _infer_riser_station_count_from_dxf(doc: ezdxf.document.Drawing, resolved_role: str) -> int:
    """Infer expected riser callout count (`L1..Ln`) directly from drawn riser circles/shafts when `model` is omitted."""
    msp = doc.modelspace()
    if resolved_role == "axonometric":
        supp_shafts = [
            e
            for e in msp
            if e.is_alive
            and str(e.dxf.get("layer", "")).upper() in {"HVAC-RISER-SUPP", "H-RISER-SUPP", "H-RISER", "HVAC-RISER"}
            and e.dxftype() == "LINE"
            and abs(float(e.dxf.start.x) - float(e.dxf.end.x)) <= 1.0
            and abs(float(e.dxf.end.y) - float(e.dxf.start.y)) > 8.0
        ]
        retn_shafts = [
            e
            for e in msp
            if e.is_alive
            and str(e.dxf.get("layer", "")).upper() in {"HVAC-RISER-RETN", "H-RISER-RETN"}
            and e.dxftype() == "LINE"
            and abs(float(e.dxf.start.x) - float(e.dxf.end.x)) <= 1.0
            and abs(float(e.dxf.end.y) - float(e.dxf.start.y)) > 8.0
        ]
        if supp_shafts and retn_shafts:
            return min(len(supp_shafts), len(retn_shafts))
        return max(len(supp_shafts), len(retn_shafts))

    supp_pts: list[tuple[float, float, float]] = []
    retn_pts: list[tuple[float, float, float]] = []
    generic_pts: list[tuple[float, float, float]] = []
    for ent in msp:
        if not ent.is_alive or ent.dxftype() != "CIRCLE":
            continue
        lyr = str(ent.dxf.get("layer", "") or "").upper()
        cx, cy = float(ent.dxf.center.x), float(ent.dxf.center.y)
        r = abs(float(ent.dxf.get("radius", 0.0) or 0.0))
        if lyr in {"HVAC-RISER-SUPP", "H-RISER-SUPP"}:
            supp_pts.append((cx, cy, r))
        elif lyr in {"HVAC-RISER-RETN", "H-RISER-RETN"}:
            retn_pts.append((cx, cy, r))
        elif lyr in {"H-RISER", "HVAC-RISER", "RISER"}:
            generic_pts.append((cx, cy, r))

    if supp_pts and retn_pts:
        # Pair supply & return riser circles (`drafter.py` places double-pipe risers 300 mm apart, while
        # `plan_1f` / `plan_5f` also have 1 unpaired main supply riser circle of radius 210 mm).
        used_retn: set[int] = set()
        paired = 0
        max_pair_dist = 1500.0 if max((abs(p[0]) for p in (*supp_pts, *retn_pts)), default=0.0) > 1500.0 else 15.0
        for sx, sy, _sr in supp_pts:
            best_j = None
            best_d = max_pair_dist
            for j, (rx, ry, _rr) in enumerate(retn_pts):
                if j in used_retn:
                    continue
                d = ((sx - rx) ** 2 + (sy - ry) ** 2) ** 0.5
                if d <= best_d:
                    best_d = d
                    best_j = j
            if best_j is not None:
                used_retn.add(best_j)
                paired += 1
        if paired > 0:
            return paired + len(generic_pts)
        return min(len(supp_pts), len(retn_pts)) + len(generic_pts)

    single_pool = generic_pts or supp_pts or retn_pts
    if not single_pool:
        return 0
    cluster_tol = 450.0 if max((abs(p[0]) for p in single_pool), default=0.0) > 1500.0 else 5.0
    clusters: list[tuple[float, float]] = []
    for px, py, _pr in single_pool:
        if all(((px - cx) ** 2 + (py - cy) ** 2) ** 0.5 > cluster_tol for cx, cy in clusters):
            clusters.append((px, py))
    return len(clusters)


def _measure_axonometric_floor_and_radiator_coverage(
    doc: ezdxf.document.Drawing,
    texts: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Measure drawn floor elevation lines, roof elevation, riser spans, and per-floor radiator polylines on axonometric DXF."""
    msp = doc.modelspace()
    floor_elev_labels: dict[int, tuple[float, float]] = {}  # fl -> (z_m, text_y_paper)
    roof_elev_m: float | None = None
    for t in texts:
        raw = str(t.get("text", "")).strip()
        m_fl = re.match(r"^(\d+)F\s+([±+-]?\d+(?:\.\d+)?)$", raw)
        if m_fl:
            fl_no = int(m_fl.group(1))
            val_s = m_fl.group(2).replace("±", "")
            try:
                floor_elev_labels[fl_no] = (float(val_s), float(t["y"]))
            except ValueError:
                pass
            continue
        m_rf = re.match(r"^屋面\s*\+?([+-]?\d+(?:\.\d+)?)$", raw)
        if m_rf:
            try:
                roof_elev_m = float(m_rf.group(1))
            except ValueError:
                pass

    riser_shafts: list[tuple[float, float, float]] = []  # (x_paper, y_bot, y_top)
    for ent in msp:
        if not ent.is_alive:
            continue
        if str(ent.dxf.get("layer", "")) == "HVAC-RISER-SUPP" and ent.dxftype() == "LINE":
            x1, y1 = float(ent.dxf.start.x), float(ent.dxf.start.y)
            x2, y2 = float(ent.dxf.end.x), float(ent.dxf.end.y)
            if abs(x1 - x2) <= 1.0 and abs(y2 - y1) > 8.0:
                riser_shafts.append((0.5 * (x1 + x2), min(y1, y2), max(y1, y2)))

    rad_boxes: list[tuple[float, float, float, float]] = []
    for ent in msp:
        if not ent.is_alive:
            continue
        if str(ent.dxf.get("layer", "")) == "HVAC-RADIATOR" and ent.dxftype() == "LWPOLYLINE" and bool(ent.closed):
            pts = [(float(p[0]), float(p[1])) for p in ent.get_points("xy")]
            if pts:
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                rad_boxes.append((min(xs), min(ys), max(xs), max(ys)))

    drawn_by_floor: dict[int, int] = {fl: 0 for fl in sorted(floor_elev_labels)}
    unassigned_rads = 0
    truncated_risers = 0
    if floor_elev_labels and riser_shafts:
        fl_sorted = sorted(floor_elev_labels)
        y1_paper = floor_elev_labels[fl_sorted[0]][1]
        rel_elev_y = {fl: floor_elev_labels[fl][1] - y1_paper for fl in fl_sorted}
        if len(fl_sorted) >= 2:
            step_paper = (floor_elev_labels[fl_sorted[-1]][1] - y1_paper) / max(1, fl_sorted[-1] - fl_sorted[0])
        else:
            step_paper = 60.0

        max_rad_y_per_riser: dict[int, float] = {}
        for rx0, ry0, rx1, ry1 in rad_boxes:
            rcx = 0.5 * (rx0 + rx1)
            best_idx = None
            best_score = 1e9
            for idx_s, (sx, sy_bot, sy_top) in enumerate(riser_shafts):
                dx = abs(rcx - sx)
                if dx < 22.0 and (sy_bot - 12.0) <= ry0 <= (sy_top + 12.0):
                    rel_y_cand = ry0 - sy_bot
                    fl_err = min(abs(rel_y_cand - rel_elev_y[fl]) for fl in fl_sorted)
                    score_cand = dx + 0.65 * fl_err
                    if score_cand < best_score:
                        best_score = score_cand
                        best_idx = idx_s
            if best_idx is None:
                unassigned_rads += 1
                continue
            max_rad_y_per_riser[best_idx] = max(max_rad_y_per_riser.get(best_idx, ry1), ry1)
            rel_y = ry0 - riser_shafts[best_idx][1]
            best_fl = min(fl_sorted, key=lambda fl: abs(rel_y - rel_elev_y[fl]))
            if abs(rel_y - rel_elev_y[best_fl]) <= max(18.0, 0.58 * abs(step_paper)):
                drawn_by_floor[best_fl] = drawn_by_floor.get(best_fl, 0) + 1
            else:
                unassigned_rads += 1

        # Check every return/supply riser reaches at least its highest radiator!
        retn_shafts = [
            (
                0.5 * (float(e.dxf.start.x) + float(e.dxf.end.x)),
                min(float(e.dxf.start.y), float(e.dxf.end.y)),
                max(float(e.dxf.start.y), float(e.dxf.end.y)),
            )
            for e in msp
            if e.is_alive
            and str(e.dxf.get("layer", "")) == "HVAC-RISER-RETN"
            and e.dxftype() == "LINE"
            and abs(float(e.dxf.start.x) - float(e.dxf.end.x)) <= 1.0
        ]
        for idx_s, max_ry in max_rad_y_per_riser.items():
            sx, sy_bot, _sy_top = riser_shafts[idx_s]
            near_ret = min(
                retn_shafts,
                key=lambda rs: abs((rs[0] - sx) - 1.45) + 0.35 * abs(rs[1] - sy_bot),
                default=None,
            )
            if near_ret is not None and near_ret[2] + 3.0 < max_ry:
                truncated_risers += 1

    return {
        "floor_numbers_drawn": sorted(floor_elev_labels),
        "roof_elevation_m": roof_elev_m,
        "radiator_polylines_total": len(rad_boxes),
        "radiators_drawn_by_floor": drawn_by_floor,
        "unassigned_radiators": unassigned_rads,
        "truncated_return_risers": truncated_risers,
    }


def _parse_hvac_plan_role_floor(
    role_key: str,
    rad_floors: Sequence[int],
    min_flr: int,
    std_rep_flr: int,
    top_rep_flr: int,
    max_flr: int,
) -> tuple[str, int] | None:
    """Resolve any floor-plan role key (`plan_1f`, `plan_6f`, `plan_2_5f`, etc.) to `(plan_tier, target_floor)`."""
    rk = str(role_key or "").strip().lower()
    m_rng = re.fullmatch(r"plan_(\d+)_(\d+)f", rk)
    if m_rng:
        fa, fb = sorted((int(m_rng.group(1)), int(m_rng.group(2))))
        in_rng = [f for f in rad_floors if fa <= f <= fb]
        return ("standard", in_rng[0] if in_rng else std_rep_flr)
    m_one = re.fullmatch(r"plan_(\d+)f", rk)
    if m_one:
        fl = int(m_one.group(1))
        if fl in rad_floors or min_flr <= fl <= max_flr:
            target_fl = fl
        elif rk == "plan_5f":
            target_fl = top_rep_flr
        else:
            target_fl = fl
        if target_fl == min_flr:
            return ("ground", target_fl)
        if target_fl == top_rep_flr or fl >= max_flr:
            return ("top", target_fl)
        return ("standard", target_fl)
    return None


def audit_single_hvac_dxf(
    dxf_path: Path,
    *,
    doc: ezdxf.document.Drawing | None = None,
    model: HeatingNetworkModel | None = None,
    expected_riser_ids: Sequence[str] = (),
    expected_pipe_dns: Sequence[str] = (),
    require_arch_layers: bool = False,
    sheet_role: str = "auto",
    expected_riser_count: int | None = None,
    expected_radiator_count: int | None = None,
    expected_floor_count: int | None = None,
    expected_roof_elevation_m: float | None = None,
    expected_radiators_by_floor: Mapping[int, int] | None = None,
    expected_supply_main_count: int | None = None,
    expected_return_main_count: int | None = None,
    expected_text_Snippets: Sequence[str] = (),
    expected_plan_floors: Sequence[int] | None = None,
    require_balancing_audit: bool = False,
) -> dict[str, Any]:
    """Audit a single HVAC DXF sheet for structure, GB/T 50114 layers, font glyph coverage, and label collisions."""
    path = Path(dxf_path).expanduser().resolve(strict=True)
    if doc is None:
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
            for ins_e in doc.modelspace().query("INSERT"):
                if str(ins_e.dxf.get("name", "")).upper().startswith("HVAC_"):
                    continue
                try:
                    for v_idx, ve in enumerate(ins_e.virtual_entities()):
                        if v_idx >= 2000:
                            break
                        if str(ve.dxf.get("layer", "")).startswith("ARCH-"):
                            arch_ent_count += 1
                except Exception:
                    pass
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
                "message": f"{path.name}: 可编辑 TEXT/MTEXT/ATTRIB 数量过少 ({len(texts)})，疑似漏标或文字被炸碎为轮廓",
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

    # 3. HVAC horizontal TEXT/MTEXT-to-TEXT/MTEXT overlap check (Sec 9.3)
    hvac_horiz_boxes: list[tuple[tuple[float, float, float, float], dict[str, Any]]] = []
    for t in texts:
        if t["layer"] == "HVAC-TEXT" and abs(t["rotation"]) < 1.0 and t["text"].strip():
            lines = [ln for ln in str(t["text"]).splitlines() if ln] or [str(t["text"])]
            longest_line = max(lines, key=len)
            box = estimate_text_box_mm(
                longest_line,
                t["x"],
                t["y"],
                t["height"],
                align=t["align"],
                pad=-0.08 * t["height"],
            )
            if len(lines) > 1:
                extra_h = (len(lines) - 1) * 1.35 * t["height"]
                box = (box[0], box[1] - extra_h, box[2], box[3])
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

    # 4. Resolve sheet role, model/geometry riser expectations FIRST, then run Riser ID & Pipe Diameter checks (Sec 9.4)
    joined_text = "\n".join(t["text"] for t in texts)
    inferred_role = _infer_hvac_sheet_role(doc, path, joined_text)
    if sheet_role == "auto":
        resolved_role = inferred_role
    elif sheet_role in {"plan_1f", "plan_2_4f", "plan_5f", "axonometric", "notes_schedule", "general"}:
        resolved_role = sheet_role
    elif sheet_role.startswith("plan_"):
        resolved_role = inferred_role if inferred_role in {"plan_1f", "plan_2_4f", "plan_5f"} else "plan_2_4f"
    else:
        resolved_role = inferred_role
    geom_counts = _count_hvac_geometry_by_category(doc)
    claimed_floor_info = extract_dxf_claimed_floors(texts)

    if model is not None and resolved_role in {"plan_1f", "plan_2_4f", "plan_5f"}:
        model_fl_set = set(model.inferred_floors())
        title_fl_set = set(claimed_floor_info["title_floors"])
        ref_fl_set = set(claimed_floor_info["reference_floors"])
        out_of_model_fls = sorted((title_fl_set | ref_fl_set) - model_fl_set)
        if out_of_model_fls:
            issues.append(
                {
                    "code": "HVAC_SHEET_FLOOR_MISMATCH",
                    "severity": "error",
                    "sheet": path.name,
                    "claimed_floors": sorted(title_fl_set | ref_fl_set),
                    "model_floors": sorted(model_fl_set),
                    "invalid_floors": out_of_model_fls,
                    "message": (
                        f"{path.name}: 图框标题或立管标注声称楼层 {out_of_model_fls} 超出输入模型实际楼层范围 {sorted(model_fl_set)}"
                    ),
                }
            )
        elif expected_plan_floors is not None:
            exp_fl_set = {int(f) for f in expected_plan_floors}
            if not title_fl_set or title_fl_set != exp_fl_set:
                issues.append(
                    {
                        "code": "HVAC_SHEET_FLOOR_MISMATCH",
                        "severity": "error",
                        "sheet": path.name,
                        "claimed_floors": sorted(title_fl_set),
                        "expected_floors": sorted(exp_fl_set),
                        "model_floors": sorted(model_fl_set),
                        "message": (
                            f"{path.name}: 图面读回楼层 {sorted(title_fl_set)} 与模型平面分组目标楼层 {sorted(exp_fl_set)} 不一致"
                        ),
                    }
                )

    plan_station_count: int | None = None
    required_floor_ids = list(range(1, expected_floor_count + 1)) if expected_floor_count is not None else None
    if model is not None:
        from .drafter import _derive_model_floor_profile

        m_floors, _, _, m_roof_z = _derive_model_floor_profile(model)
        rad_flrs = sorted({int(rad.floor) for rad in model.radiators if int(rad.floor) >= 1})
        mid_rad_flrs = [f for f in rad_flrs if m_floors[0] < f < m_floors[-1]]
        rep_std_fl = mid_rad_flrs[0] if mid_rad_flrs else min(2, m_floors[-1])
        rep_top_fl = rad_flrs[-1] if rad_flrs else m_floors[-1]

        if not expected_riser_ids:
            expected_riser_ids = tuple(r.riser_id for r in model.risers)
        if expected_riser_count is None:
            expected_riser_count = len(model.risers)
        if required_floor_ids is None:
            # A network may serve e.g. floors 1, 2 and 5. The drafter uses these same IDs.
            required_floor_ids = m_floors
        if expected_roof_elevation_m is None:
            expected_roof_elevation_m = m_roof_z
        if resolved_role == "axonometric":
            if expected_radiator_count is None:
                expected_radiator_count = len(model.radiators)
            if expected_radiators_by_floor is None:
                expected_radiators_by_floor = {
                    fl: sum(1 for rad in model.radiators if int(rad.floor) == fl)
                    for fl in m_floors
                }
            if expected_supply_main_count is None:
                expected_supply_main_count = sum(1 for s in model.pipe_segments if s.role == "supply_main")
            if expected_return_main_count is None:
                expected_return_main_count = sum(
                    1 for s in model.pipe_segments if s.role in {"return_main", "total_return_main"}
                )
        elif (
            plan_info_single := _parse_hvac_plan_role_floor(
                resolved_role, rad_flrs, m_floors[0], rep_std_fl, rep_top_fl, m_floors[-1]
            )
        ) is not None:
            _p_tier, target_fl_s = plan_info_single
            rads_fl_list = [rad for rad in model.radiators if int(rad.floor) == target_fl_s]
            plan_station_count = len(rads_fl_list)
            if expected_radiator_count is None:
                expected_radiator_count = sum(len(rad.group_sections) for rad in rads_fl_list)
    elif resolved_role != "notes_schedule":
        if re.fullmatch(r"plan_\d+(?:_\d+)?f", str(resolved_role), re.IGNORECASE) and expected_radiator_count is None:
            m_plan_grp = re.search(r"(?:本层共布置散热器|共设散热器|每层均为)\s*(\d+)\s*组", joined_text)
            if m_plan_grp:
                expected_radiator_count = int(m_plan_grp.group(1))
        inferred_riser_n = _infer_riser_station_count_from_dxf(doc, resolved_role)
        if not expected_riser_ids:
            if inferred_riser_n > 0:
                expected_riser_ids = tuple(f"L{idx}" for idx in range(1, inferred_riser_n + 1))
            elif geom_counts["radiators"] > 0 and (
                geom_counts["supply_main_pipes"] + geom_counts["return_main_pipes"] + geom_counts["branch_pipes"]
            ) > 0:
                mentioned_risers = sorted(set(re.findall(r"(?<![A-Za-z0-9])L\d+(?![0-9])", joined_text)))
                if not mentioned_risers:
                    expected_riser_ids = ("L1",)
                elif expected_riser_count is None:
                    expected_riser_count = len(mentioned_risers)
        if expected_riser_count is None and inferred_riser_n > 0:
            expected_riser_count = inferred_riser_n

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
                "missing_risers": missing_risers,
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

    has_tot_retn_geom = any(
        e.is_alive and str(e.dxf.get("layer", "")).upper() == "HVAC-PIPE-RETN-TOTAL"
        for e in doc.modelspace()
    )
    if "异程式" in joined_text and ("同程总回水管" in joined_text or has_tot_retn_geom):
        issues.append(
            {
                "code": "HVAC_RETURN_ARRANGEMENT_CONTRADICTION",
                "severity": "error",
                "message": f"{path.name}: 设计说明声称『异程式』，但图面实际绘有同程总回水管 (HVAC-PIPE-RETN-TOTAL / Z1)",
            }
        )

    # 4b. Thermal parameter & mass-flow balance self-consistency check across sheet texts and `model`
    drawn_temp_pairs: list[tuple[float, float, str]] = []
    for m_tp in re.finditer(r"(?<!\d)(?P<tg>\d{2,3}(?:\.\d+)?)\s*/\s*(?P<th>\d{2,3}(?:\.\d+)?)\s*℃", joined_text):
        try:
            tg_v = float(m_tp.group("tg"))
            th_v = float(m_tp.group("th"))
            drawn_temp_pairs.append((tg_v, th_v, m_tp.group(0)))
        except ValueError:
            continue

    for tg_v, th_v, raw_tp in drawn_temp_pairs:
        if tg_v <= th_v:
            issues.append(
                {
                    "code": "HVAC_THERMAL_PARAMETER_CONTRADICTION",
                    "severity": "error",
                    "message": f"{path.name}: 图面供回水温度标注违反热媒温差逻辑 ({raw_tp!r} 供水温度不高于回水温度)",
                }
            )
            break

    if len(drawn_temp_pairs) >= 2:
        ref_tg, ref_th, ref_raw = drawn_temp_pairs[0]
        for tg_v, th_v, raw_tp in drawn_temp_pairs[1:]:
            if abs(tg_v - ref_tg) > 0.5 or abs(th_v - ref_th) > 0.5:
                issues.append(
                    {
                        "code": "HVAC_THERMAL_PARAMETER_CONTRADICTION",
                        "severity": "error",
                        "message": f"{path.name}: 图面存在前后矛盾的供回水温度标注 ({ref_raw!r} vs {raw_tp!r})",
                    }
                )
                break

    drawn_flows_kgh: list[tuple[float, str]] = []
    for m_fl in re.finditer(r"\bG\s*=\s*(?P<g>\d+(?:\.\d+)?)\s*(?P<u>kg/h|t/h)", joined_text):
        try:
            g_raw = float(m_fl.group("g"))
            unit_s = m_fl.group("u")
            g_kgh_v = g_raw * 1000.0 if unit_s == "t/h" else g_raw
            drawn_flows_kgh.append((g_kgh_v, m_fl.group(0)))
        except ValueError:
            continue

    if len(drawn_flows_kgh) >= 2:
        ref_g, ref_g_raw = drawn_flows_kgh[0]
        for g_v, raw_g_s in drawn_flows_kgh[1:]:
            tol_g = max(15.0, 0.03 * max(ref_g, g_v, 1.0))
            if abs(g_v - ref_g) > tol_g:
                issues.append(
                    {
                        "code": "HVAC_THERMAL_PARAMETER_CONTRADICTION",
                        "severity": "error",
                        "message": f"{path.name}: 图面存在前后矛盾的设计流量标注 ({ref_g_raw!r} vs {raw_g_s!r})",
                    }
                )
                break

    if model is not None:
        try:
            model_tg = float(model.parameters.get("supply_temp_c", 75.0))
            model_th = float(model.parameters.get("return_temp_c", 50.0))
        except (TypeError, ValueError):
            model_tg, model_th = 75.0, 50.0
        for tg_v, th_v, raw_tp in drawn_temp_pairs:
            if abs(tg_v - model_tg) > 0.5 or abs(th_v - model_th) > 0.5:
                issues.append(
                    {
                        "code": "HVAC_THERMAL_PARAMETER_CONTRADICTION",
                        "severity": "error",
                        "message": (
                            f"{path.name}: 图面热媒温度 {raw_tp!r} 与模型参数 {model_tg:g}/{model_th:g}℃ 不一致"
                        ),
                    }
                )
                break

        exp_g_kgh = float(model.effective_design_flow_kg_h())
        if exp_g_kgh > 0.0:
            tol_model_g = max(15.0, 0.03 * exp_g_kgh)
            for g_v, raw_g_s in drawn_flows_kgh:
                if abs(g_v - exp_g_kgh) > tol_model_g:
                    issues.append(
                        {
                            "code": "HVAC_THERMAL_PARAMETER_CONTRADICTION",
                            "severity": "error",
                            "message": (
                                f"{path.name}: 图面流量标注 {raw_g_s!r} ({g_v:.0f} kg/h) 与热平衡计算流量 "
                                f"{exp_g_kgh:.0f} kg/h 不一致"
                            ),
                        }
                    )
                    break

    # 4c. Hydraulic velocity / specific friction limit & false-inequality check (standalone DXF text + model segments)
    compact_text = re.sub(r"\s+", " ", joined_text)
    hyd_text_err: str | None = None
    for m_ineq in re.finditer(
        r"(?P<a>\d+(?:\.\d+)?)\s*(?P<u1>m/s|Pa/m)?\s*(?:≤|<=)\s*(?P<b>\d+(?:\.\d+)?)\s*(?P<u2>m/s|Pa/m)",
        compact_text,
    ):
        a_val = float(m_ineq.group("a"))
        b_val = float(m_ineq.group("b"))
        if a_val > b_val + 1e-6:
            hyd_text_err = f"{path.name}: 图面存在违反数学逻辑的虚假水力限值不等式 {m_ineq.group(0)!r} ({a_val} > {b_val})"
            break
    if hyd_text_err is None:
        if "[超限]" in compact_text or "水力选径超限" in compact_text:
            hyd_text_err = f"{path.name}: 图面标注水力选径超限（流速或比摩阻超出 GB 50736 上限）"
        else:
            for m_vel in re.finditer(r"设计流速\s*(?P<v>\d+(?:\.\d+)?)\s*m/s", compact_text):
                v_drawn = float(m_vel.group("v"))
                if v_drawn > 1.50 + 1e-3:
                    hyd_text_err = f"{path.name}: 图面标注设计流速 {v_drawn} m/s 超出 GB 50736 干管上限 1.50 m/s"
                    break
    unverified_model_segments: list[dict[str, Any]] = []
    if hyd_text_err is not None:
        issues.append(
            {
                "code": "HVAC_HYDRAULIC_LIMIT_EXCEEDED",
                "severity": "error",
                "message": hyd_text_err,
            }
        )
    if model is not None:
        model_hyd_issues, unverified_model_segments = audit_model_pipe_hydraulics_and_balance(model)
        existing_codes = {i["code"] for i in issues}
        for mh in model_hyd_issues:
            if mh["code"] == "HVAC_HYDRAULIC_LIMIT_EXCEEDED" and "HVAC_HYDRAULIC_LIMIT_EXCEEDED" in existing_codes:
                continue
            issues.append({**mh, "message": f"{path.name}: {mh['message']}"})

    # 4d. Closed-loop auto-sized pipe DN callout, balancing valve symbol, & authority/imbalance schedule audit
    meta_auto_sized = False
    try:
        if "ACAD_CAD_SKILL" in doc.rootdict and "hvac_sheet_summary" in doc.rootdict["ACAD_CAD_SKILL"]:
            meta_obj = json.loads(str(doc.rootdict["ACAD_CAD_SKILL"]["hvac_sheet_summary"].dxf.text))
            meta_auto_sized = bool(meta_obj.get("auto_sized_hydraulics"))
    except Exception:
        meta_auto_sized = False

    model_auto_sized = bool(model is not None and model.parameters.get("auto_sized_hydraulics"))
    balancing_active = bool(
        require_balancing_audit
        or model_auto_sized
        or meta_auto_sized
        or ("水力平衡与阀门权度整定表" in joined_text)
    )
    bal_valve_symbol_count = sum(
        1
        for e in doc.modelspace()
        if e.is_alive and e.dxftype() == "INSERT" and str(e.dxf.get("name", "")).upper() == "HVAC_VALVE_BAL"
    )
    balancing_audit: dict[str, Any] = {
        "active": balancing_active,
        "has_balancing_schedule_table": "水力平衡与阀门权度整定表" in joined_text,
        "balancing_valve_symbol_count": bal_valve_symbol_count,
        "drawn_authorities": [],
        "drawn_imbalance_pcts": [],
        "drawn_kv_values": [],
        "drawn_preset_turns": [],
    }

    if model is not None and resolved_role in {"plan_1f", "plan_5f", "axonometric"}:
        seg_dn_map = {str(s.segment_id).upper(): str(s.dn).upper() for s in model.pipe_segments if s.segment_id and s.dn}
        stale_seg_callouts: list[str] = []
        for m_sc in re.finditer(r"(?<![A-Za-z0-9])(?P<sid>[GHZ]\d+)\s*[:： ]\s*(?P<dn>DN\d+)(?![0-9])", joined_text):
            sid_u = m_sc.group("sid").upper()
            dn_u = m_sc.group("dn").upper()
            if sid_u in seg_dn_map and seg_dn_map[sid_u] != dn_u:
                stale_seg_callouts.append(f"{sid_u}(图面={dn_u} != 模型={seg_dn_map[sid_u]})")
        if stale_seg_callouts:
            issues.append(
                {
                    "code": "HVAC_PIPE_DN_CALLOUT_MISMATCH",
                    "severity": "error",
                    "mismatches": stale_seg_callouts,
                    "message": f"{path.name}: 图面管段管径标注与水力模型不一致：{', '.join(stale_seg_callouts[:8])}",
                }
            )

    if balancing_active:
        # Scope `S=` valve authority extraction strictly to:
        #   (a) 《水力平衡与阀门权度整定表》 table cells (aligned with "阀门权度" column or enclosing table box),
        #   (b) callouts spatially associated with `HVAC_VALVE_BAL` block inserts, or
        #   (c) explicit valve-authority text phrases ("权度" / "平衡阀" / "Kv="),
        # while unconditionally excluding pipe-slope / drainage notes ("坡度", "排水", "泄水", "坡向", "找坡").
        _SLOPE_NOTE_RE = re.compile(r"(坡度|坡向|排水|泄水|找坡|坡降)")
        _EXPLICIT_AUTH_CONTEXT_RE = re.compile(r"(权度|平衡阀|\bKv\s*=)", re.IGNORECASE)
        _S_VAL_RE = re.compile(r"\bS\s*(?:=|≥|>=)\s*(\d+(?:\.\d+)?)")

        bal_insert_pts: list[tuple[float, float]] = []
        raw_text_records: list[tuple[str, float, float]] = []
        for ent in doc.modelspace():
            if not ent.is_alive:
                continue
            dt = ent.dxftype()
            if dt == "INSERT" and str(ent.dxf.get("name", "")).upper() == "HVAC_VALVE_BAL":
                ins = ent.dxf.insert
                bal_insert_pts.append((float(ins.x), float(ins.y)))
            elif dt == "TEXT":
                ins = ent.dxf.get("align_point") if (ent.dxf.get("halign", 0) or ent.dxf.get("valign", 0)) and ent.dxf.hasattr("align_point") else ent.dxf.insert
                raw_text_records.append((str(ent.dxf.text or ""), float(ins.x), float(ins.y)))
            elif dt == "MTEXT":
                ins = ent.dxf.insert
                raw_text_records.append((str(ent.plain_text() or ""), float(ins.x), float(ins.y)))

        auth_col_headers = [(tx_x, tx_y) for tx_s, tx_x, tx_y in raw_text_records if "阀门权度" in tx_s]
        sched_titles = [(tx_x, tx_y) for tx_s, tx_x, tx_y in raw_text_records if "水力平衡与阀门权度整定表" in tx_s]

        drawn_s_vals: list[float] = []
        for tx_s, tx_x, tx_y in raw_text_records:
            if "S" not in tx_s or _SLOPE_NOTE_RE.search(tx_s):
                continue
            in_auth_col = any(
                abs(tx_x - hx) <= 22.0 and (hy - 160.0) <= tx_y <= (hy + 3.0)
                for hx, hy in auth_col_headers
            )
            in_sched_box = any(
                abs(tx_x - sx) <= 135.0 and (sy - 170.0) <= tx_y <= (sy + 4.0)
                for sx, sy in sched_titles
            )
            near_bal_valve = any(math.hypot(tx_x - bx, tx_y - by) <= 28.0 for bx, by in bal_insert_pts)
            has_explicit_ctx = bool(_EXPLICIT_AUTH_CONTEXT_RE.search(tx_s))
            if in_auth_col or in_sched_box or near_bal_valve or has_explicit_ctx:
                for m_s in _S_VAL_RE.finditer(tx_s):
                    drawn_s_vals.append(float(m_s.group(1)))
        drawn_imb_vals = [
            float(m.group(1))
            for m in re.finditer(r"不平衡(?:率)?\s*[=:：]?\s*(\d+(?:\.\d+)?)\s*%", joined_text)
        ]
        drawn_kv_vals = [float(m.group(1)) for m in re.finditer(r"\bKv\s*=\s*(\d+(?:\.\d+)?)", joined_text)]
        drawn_turn_vals = [float(m.group(1)) for m in re.finditer(r"(\d+(?:\.\d+)?)\s*圈", joined_text)]
        balancing_audit["drawn_authorities"] = drawn_s_vals
        balancing_audit["drawn_imbalance_pcts"] = drawn_imb_vals
        balancing_audit["drawn_kv_values"] = drawn_kv_vals
        balancing_audit["drawn_preset_turns"] = drawn_turn_vals

        exp_bal_valves = (len(model.risers) if model is not None and model.risers else 1)
        if resolved_role in {"plan_1f", "plan_2_4f", "plan_5f", "axonometric"} and bal_valve_symbol_count < exp_bal_valves:
            issues.append(
                {
                    "code": "HVAC_MISSING_BALANCING_VALVE_SYMBOLS",
                    "severity": "error",
                    "drawn_count": bal_valve_symbol_count,
                    "expected_count": exp_bal_valves,
                    "message": (
                        f"{path.name}: 图面静态水力平衡阀图块 (HVAC_VALVE_BAL) 数量不足 "
                        f"(实绘 {bal_valve_symbol_count} < 预期 {exp_bal_valves})"
                    ),
                }
            )
        if "水力平衡与阀门权度整定表" not in joined_text:
            issues.append(
                {
                    "code": "HVAC_BALANCING_SCHEDULE_MISSING",
                    "severity": "error",
                    "message": f"{path.name}: 自动水力选径图面缺失《水力平衡与阀门权度整定表》",
                }
            )
        if not drawn_kv_vals or not drawn_turn_vals:
            issues.append(
                {
                    "code": "HVAC_BALANCING_KV_MISMATCH",
                    "severity": "error",
                    "message": f"{path.name}: 图面缺失平衡阀整定 Kv 值或预调开度圈数标注",
                }
            )
        low_s_drawn = [v for v in drawn_s_vals if v < 0.30 - 1e-3]
        if low_s_drawn:
            issues.append(
                {
                    "code": "HVAC_VALVE_AUTHORITY_TOO_LOW",
                    "severity": "error",
                    "min_authority": min(low_s_drawn),
                    "message": f"{path.name}: 图面平衡阀权度 S={min(low_s_drawn):.2f} < 0.30 下限要求",
                }
            )
        high_imb_drawn = [v for v in drawn_imb_vals if v >= 5.0 - 1e-6 and v > 5.0]
        if high_imb_drawn:
            issues.append(
                {
                    "code": "HVAC_LOOP_IMBALANCE_EXCEEDED",
                    "severity": "error",
                    "max_imbalance_pct": max(high_imb_drawn),
                    "message": f"{path.name}: 图面并联环路不平衡率 {max(high_imb_drawn):.2f}% 超出 5% 整定上限",
                }
            )

        if model is not None and model.risers:
            model_s_vals = [
                (max(0.0, float(r.balancing_dp_pa)) / 1000.0)
                / max(1e-6, float(r.loop_dp_kpa) + max(0.0, float(r.balancing_dp_pa)) / 1000.0)
                for r in model.risers
            ]
            if model_s_vals and min(model_s_vals) < 0.30 - 1e-3 and not low_s_drawn:
                issues.append(
                    {
                        "code": "HVAC_VALVE_AUTHORITY_TOO_LOW",
                        "severity": "error",
                        "min_authority": round(min(model_s_vals), 4),
                        "message": f"{path.name}: 模型立管平衡阀最低权度 S={min(model_s_vals):.3f} < 0.30",
                    }
                )
            eff_tot_dps = [float(r.loop_dp_kpa) + max(0.0, float(r.balancing_dp_pa)) / 1000.0 for r in model.risers]
            if len(eff_tot_dps) >= 2:
                m_imb_pct = ((max(eff_tot_dps) - min(eff_tot_dps)) / max(1e-6, max(eff_tot_dps))) * 100.0
                if m_imb_pct > 5.0 + 1e-4 and not high_imb_drawn:
                    issues.append(
                        {
                            "code": "HVAC_LOOP_IMBALANCE_EXCEEDED",
                            "severity": "error",
                            "max_imbalance_pct": round(m_imb_pct, 3),
                            "message": f"{path.name}: 模型并联立管整定后不平衡率 {m_imb_pct:.2f}% 超出 5% 上限",
                        }
                    )
            sched_cfg = model.parameters.get("riser_balancing_schedule")
            if isinstance(sched_cfg, list) and sched_cfg:
                missing_kv_tags: list[str] = []
                for s_row in sched_cfg:
                    if not isinstance(s_row, Mapping):
                        continue
                    rid_s = str(s_row.get("riser_id") or "")
                    kv_s = s_row.get("kv_setting")
                    if kv_s is not None:
                        kv_tok = f"Kv={float(kv_s):.2f}"
                        if kv_tok not in joined_text:
                            missing_kv_tags.append(f"{rid_s}:{kv_tok}")
                if missing_kv_tags:
                    issues.append(
                        {
                            "code": "HVAC_BALANCING_KV_MISMATCH",
                            "severity": "error",
                            "missing_kv": missing_kv_tags,
                            "message": f"{path.name}: 图面缺失或失配平衡阀 Kv 整定标注：{', '.join(missing_kv_tags[:6])}",
                        }
                    )

    # 5. Actual plotted HVAC geometry & model-consistent per-floor verification (catches deleted/unplotted floors, risers, or radiators!)
    missing_components: list[str] = []
    axon_coverage: dict[str, Any] | None = None

    min_risers = max(1, expected_riser_count) if expected_riser_count is not None else max(1, len(expected_riser_ids))
    min_rads = max(0, expected_radiator_count) if expected_radiator_count is not None else 1
    if plan_station_count is not None:
        exp_rad_branch_ents = plan_station_count + min_rads
    else:
        paired_extra = sum(t["text"].count("+") for t in texts if "片" in t["text"] and "+" in t["text"])
        est_stations = max(1, min_rads - paired_extra) if min_rads > 0 else 0
        exp_rad_branch_ents = est_stations + min_rads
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
        exp_br_1f = min_risers + exp_rad_branch_ents
        if geom_counts["branch_pipes"] < exp_br_1f:
            missing_components.append(f"回水立管/散热器支管图元(实绘 {geom_counts['branch_pipes']} < 预期 {exp_br_1f})")
    elif resolved_role == "plan_2_4f":
        if geom_counts["supply_risers"] < min_risers or geom_counts["return_risers"] < min_risers:
            missing_components.append(
                f"立管圆图元(供水 {geom_counts['supply_risers']}/回水 {geom_counts['return_risers']} < 预期 {min_risers})"
            )
        if min_rads > 0 and geom_counts["radiators"] < min_rads:
            missing_components.append(f"散热器图元(实绘 {geom_counts['radiators']} < 预期 {min_rads})")
        if min_rads > 0 and geom_counts["branch_pipes"] < exp_rad_branch_ents:
            missing_components.append(f"散热器供回水支管图元(实绘 {geom_counts['branch_pipes']} < 预期 {exp_rad_branch_ents})")
    elif resolved_role == "plan_5f":
        if geom_counts["supply_main_pipes"] < min_supp_mains:
            missing_components.append(f"供水干管图元(实绘 {geom_counts['supply_main_pipes']} < 预期 {min_supp_mains})")
        if geom_counts["supply_risers"] < min_risers or geom_counts["return_risers"] < min_risers:
            missing_components.append(
                f"立管圆图元(供水 {geom_counts['supply_risers']}/回水 {geom_counts['return_risers']} < 预期 {min_risers})"
            )
        if min_rads > 0 and geom_counts["radiators"] < min_rads:
            missing_components.append(f"散热器图元(实绘 {geom_counts['radiators']} < 预期 {min_rads})")
        exp_br_5f = min_risers + exp_rad_branch_ents
        if geom_counts["branch_pipes"] < exp_br_5f:
            missing_components.append(f"供水立管/散热器支管图元(实绘 {geom_counts['branch_pipes']} < 预期 {exp_br_5f})")
    elif resolved_role == "axonometric":
        axon_coverage = _measure_axonometric_floor_and_radiator_coverage(doc, texts)
        if geom_counts["supply_main_pipes"] < min_supp_mains:
            missing_components.append(f"轴测供水干管图元(实绘 {geom_counts['supply_main_pipes']} < 预期 {min_supp_mains})")
        if geom_counts["return_main_pipes"] < min_retn_mains:
            missing_components.append(f"轴测回水/总回水干管图元(实绘 {geom_counts['return_main_pipes']} < 预期 {min_retn_mains})")
        if geom_counts["supply_risers"] < min_risers or geom_counts["return_risers"] < min_risers:
            missing_components.append(
                f"轴测立管竖线图元(供水 {geom_counts['supply_risers']}/回水 {geom_counts['return_risers']} < 预期 {min_risers})"
            )
        actual_axon_rads = axon_coverage["radiator_polylines_total"]
        if actual_axon_rads < min_rads:
            missing_components.append(f"轴测散热器图元(实绘 {actual_axon_rads} < 预期 {min_rads})")
        if geom_counts["branch_pipes"] < 2 * min_risers:
            missing_components.append(f"轴测连接支管图元(实绘 {geom_counts['branch_pipes']} < 预期 {2 * min_risers})")

        # Standalone note vs drawn radiator consistency check even when `model` was not passed:
        # e.g. if note claims "全楼共计 16 组" with single-group stations (no '+' multi-group labels) yet only 10 drawn!
        if expected_radiator_count is None:
            m_note_grp = re.search(r"全楼共计\s*(\d+)\s*组", joined_text)
            if m_note_grp:
                claimed_groups = int(m_note_grp.group(1))
                multi_grp_extra = sum(
                    t["text"].count("+")
                    for t in texts
                    if t["text"].endswith("片") and "+" in t["text"]
                )
                implied_min_stations = max(1, claimed_groups - multi_grp_extra)
                if actual_axon_rads < implied_min_stations:
                    missing_components.append(
                        f"轴测散热器图元与图面说明不符(实绘 {actual_axon_rads} < 说明推算 {implied_min_stations})"
                    )

        if required_floor_ids is not None:
            missing_fl_markers = [
                f"{fl}F" for fl in required_floor_ids if fl not in axon_coverage["floor_numbers_drawn"]
            ]
            if missing_fl_markers:
                issues.append(
                    {
                        "code": "HVAC_MISSING_FLOOR_ELEVATION_LINES",
                        "severity": "error",
                        "missing_floors": missing_fl_markers,
                        "message": f"{path.name}: 轴测图缺失楼层标高线：{missing_fl_markers}",
                    }
                )
        if expected_roof_elevation_m is not None and axon_coverage["roof_elevation_m"] is not None:
            if abs(float(axon_coverage["roof_elevation_m"]) - float(expected_roof_elevation_m)) > 0.25:
                issues.append(
                    {
                        "code": "HVAC_STALE_ROOF_ELEVATION",
                        "severity": "error",
                        "drawn_roof_elevation_m": axon_coverage["roof_elevation_m"],
                        "expected_roof_elevation_m": expected_roof_elevation_m,
                        "message": (
                            f"{path.name}: 屋面标高标注 (+{axon_coverage['roof_elevation_m']:.3f}) "
                            f"与模型屋面标高 (+{expected_roof_elevation_m:.3f}) 不一致"
                        ),
                    }
                )
        if expected_radiators_by_floor is not None:
            drawn_fl_map = axon_coverage["radiators_drawn_by_floor"]
            fl_mismatches = [
                f"{fl}F(实绘{drawn_fl_map.get(fl, 0)} != 预期{exp_cnt})"
                for fl, exp_cnt in sorted(expected_radiators_by_floor.items())
                if drawn_fl_map.get(fl, 0) != exp_cnt
            ]
            if fl_mismatches:
                issues.append(
                    {
                        "code": "HVAC_FLOOR_RADIATOR_COUNT_MISMATCH",
                        "severity": "error",
                        "floor_mismatches": fl_mismatches,
                        "drawn_by_floor": drawn_fl_map,
                        "expected_by_floor": dict(expected_radiators_by_floor),
                        "message": f"{path.name}: 逐层核对发现楼层散热器实绘数量不符：{', '.join(fl_mismatches)}",
                    }
                )
        if axon_coverage["truncated_return_risers"] > 0:
            issues.append(
                {
                    "code": "HVAC_TRUNCATED_RISER_SHAFT",
                    "severity": "error",
                    "truncated_count": axon_coverage["truncated_return_risers"],
                    "message": f"{path.name}: 检测到 {axon_coverage['truncated_return_risers']} 组回水立管未延伸至最高层散热器标高",
                }
            )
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
        "claimed_floors": claimed_floor_info["title_floors"],
        "entity_count": len(doc.modelspace()),
        "editable_text_count": len(texts),
        "geometry_counts": geom_counts,
        "axonometric_floor_coverage": axon_coverage,
        "unverified_segments": unverified_model_segments,
        "balancing_audit": balancing_audit,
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
    require_balancing_audit: bool = False,
) -> dict[str, Any]:
    """Run full topological, per-sheet CAD, and cross-sheet consistency verification across all HVAC sheets."""
    topo_res = validate_heating_network_model(model)
    riser_ids = [r.riser_id for r in model.risers]
    supp_segs = [s for s in model.pipe_segments if s.role == "supply_main"]
    retn_segs = [s for s in model.pipe_segments if s.role in {"return_main", "total_return_main"}]
    supp_dns = model.inferred_pipe_dns_by_role("supply_main")
    retn_dns = model.inferred_pipe_dns_by_role("return_main", "total_return_main")
    riser_dns = model.inferred_riser_dns()
    branch_dns = model.inferred_branch_dns()
    z1_seg = next(
        (s for s in model.pipe_segments if s.role == "total_return_main" and s.segment_id.upper() == "Z1"),
        None,
    ) or next((s for s in model.pipe_segments if s.role == "total_return_main"), None)

    planned_specs = plan_hvac_sheet_specs_for_model(model)
    planned_by_key: dict[str, dict[str, Any]] = {str(s["sheet_key"]): s for s in planned_specs}
    planned_plan_specs = [s for s in planned_specs if s.get("is_plan")]
    effective_dxfs: dict[str, Path] = dict(sheet_dxfs)
    if expected_sheet_keys is None and len(planned_plan_specs) == 3:
        mid_k = str(planned_plan_specs[1]["sheet_key"])
        top_k = str(planned_plan_specs[2]["sheet_key"])
        if mid_k not in effective_dxfs and "plan_2_4f" in effective_dxfs:
            effective_dxfs[mid_k] = effective_dxfs.pop("plan_2_4f")
        if top_k not in effective_dxfs and "plan_5f" in effective_dxfs:
            effective_dxfs[top_k] = effective_dxfs.pop("plan_5f")

    spec_by_key = {k: (dwg_no, desc) for k, dwg_no, desc in EXPECTED_HVAC_SHEET_SPECS}
    req_keys = (
        list(expected_sheet_keys)
        if expected_sheet_keys is not None
        else [str(s["sheet_key"]) for s in planned_specs]
    )

    sheet_reports: dict[str, Any] = {}
    cross_issues: list[dict[str, Any]] = list(topo_res["issues"])
    missing_sheets: list[dict[str, str]] = []

    for req_k in req_keys:
        if req_k in planned_by_key:
            dwg_no = str(planned_by_key[req_k]["drawing_no"])
            desc = str(planned_by_key[req_k]["sheet_title"])
        else:
            dwg_no, desc = spec_by_key.get(req_k, (req_k, req_k))
        cand_path = effective_dxfs.get(req_k)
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

    floors_sorted = model.inferred_floors()
    min_flr, max_flr = floors_sorted[0], floors_sorted[-1]
    rad_flrs_set = sorted({int(r.floor) for r in model.radiators if int(r.floor) >= 1})
    mid_flrs = [f for f in rad_flrs_set if min_flr < f < max_flr] or [f for f in floors_sorted if min_flr < f < max_flr]
    std_rep_flr = mid_flrs[0] if mid_flrs else min(max_flr, 2)
    top_rep_flr = rad_flrs_set[-1] if rad_flrs_set else max_flr
    rads_1f = sum(len(r.group_sections) for r in model.radiators if r.floor == min_flr)
    rads_std = sum(len(r.group_sections) for r in model.radiators if r.floor == std_rep_flr)
    rads_top = sum(len(r.group_sections) for r in model.radiators if r.floor == top_rep_flr)
    rads_all = len(model.radiators)

    if not sheet_dxfs:
        cross_issues.append(
            {
                "code": "EMPTY_DRAWING_SET",
                "severity": "error",
                "message": "未提供任何待审暖通施工图 DXF 文件（sheet_dxfs 为空）",
            }
        )

    z1_snippets: list[str] = []
    if z1_seg is not None:
        z1_snippets.append(f"{z1_seg.segment_id}: {z1_seg.dn}")
        if z1_seg.nominal_length_m > 0:
            z1_snippets.append(f"L={z1_seg.nominal_length_m:g}m")
        z1_snippets.append(f"i={z1_seg.slope:g}")

    opened_docs: dict[str, ezdxf.document.Drawing] = {}
    exp_sec_by_plan_key: dict[str, int] = {}
    claimed_plan_union: set[int] = set()
    audited_any_plan = False

    for key, path in effective_dxfs.items():
        p_cur = Path(path)
        if not p_cur.is_file():
            continue
        try:
            doc_cached = ezdxf.readfile(p_cur)
        except Exception:
            doc_cached = None
        if doc_cached is not None:
            opened_docs[key] = doc_cached

        p_spec = planned_by_key.get(key)
        if key.startswith("extra_"):
            cross_issues.append(
                {
                    "code": "HVAC_UNEXPECTED_EXTRA_SHEET",
                    "severity": "error",
                    "sheet_key": key,
                    "dxf_path": str(path),
                    "message": f"图集目录存在超出当前模型图纸计划的多余图纸：{p_cur.name}",
                }
            )
        p_mode = str(p_spec["plan_mode"]) if p_spec is not None else ""
        plan_info = _parse_hvac_plan_role_floor(key, rad_flrs_set, min_flr, std_rep_flr, top_rep_flr, max_flr)
        is_plan = bool((p_spec is not None and p_spec.get("is_plan")) or plan_info is not None)
        is_axon = key == "axonometric" or p_mode == "axonometric"
        req_risers = riser_ids
        req_dns: list[str] = []
        req_snippets: list[str] = []
        exp_rads: int | None = None
        exp_supp_cnt: int | None = None
        exp_retn_cnt: int | None = None
        exp_plan_fls: Sequence[int] | None = (
            tuple(p_spec["floors"]) if (p_spec is not None and p_spec.get("is_plan")) else None
        )
        eff_role = "auto"

        if p_mode == "ground_1f" or (plan_info is not None and plan_info[0] == "ground"):
            eff_role = "plan_1f"
            target_fl = exp_plan_fls[0] if exp_plan_fls else (plan_info[1] if plan_info is not None else min_flr)
            exp_sec_by_plan_key[key] = sum(int(r.total_sections) for r in model.radiators if int(r.floor) == target_fl)
            exp_rads = sum(len(r.group_sections) for r in model.radiators if int(r.floor) == target_fl)
            req_dns = sorted({*retn_dns, *branch_dns})
            exp_retn_cnt = len(retn_segs)
            req_snippets = list(z1_snippets)
        elif p_mode == "top_5f" or (plan_info is not None and plan_info[0] == "top"):
            eff_role = "plan_5f"
            target_fl = exp_plan_fls[-1] if exp_plan_fls else (plan_info[1] if plan_info is not None else top_rep_flr)
            exp_sec_by_plan_key[key] = sum(int(r.total_sections) for r in model.radiators if int(r.floor) == target_fl)
            exp_rads = sum(len(r.group_sections) for r in model.radiators if int(r.floor) == target_fl)
            req_dns = sorted({*supp_dns, *branch_dns})
            exp_supp_cnt = len(supp_segs)
        elif p_mode == "standard_2_4f" or plan_info is not None:
            eff_role = "plan_2_4f"
            target_fl = exp_plan_fls[0] if exp_plan_fls else (plan_info[1] if plan_info is not None else std_rep_flr)
            exp_sec_by_plan_key[key] = sum(int(r.total_sections) for r in model.radiators if int(r.floor) == target_fl)
            exp_rads = sum(len(r.group_sections) for r in model.radiators if int(r.floor) == target_fl)
            req_dns = sorted({*riser_dns, *branch_dns})
        elif is_axon:
            eff_role = "axonometric"
            req_dns = sorted({*supp_dns, *retn_dns, *riser_dns, *branch_dns})
            exp_rads = rads_all
            exp_supp_cnt = len(supp_segs)
            exp_retn_cnt = len(retn_segs)
            req_snippets = list(z1_snippets)
        elif key == "notes_schedule" or p_mode == "notes_schedule":
            eff_role = "notes_schedule"

        rep = audit_single_hvac_dxf(
            p_cur,
            doc=doc_cached,
            model=model,
            expected_riser_ids=req_risers,
            expected_pipe_dns=req_dns,
            require_arch_layers=is_plan,
            sheet_role=eff_role,
            expected_riser_count=len(riser_ids),
            expected_radiator_count=exp_rads,
            expected_radiators_by_floor=(
                {fl: sum(1 for r in model.radiators if r.floor == fl) for fl in floors_sorted} if is_axon else None
            ),
            expected_supply_main_count=exp_supp_cnt,
            expected_return_main_count=exp_retn_cnt,
            expected_text_Snippets=req_snippets,
            expected_plan_floors=exp_plan_fls,
            require_balancing_audit=require_balancing_audit,
        )
        if rep["sheet_role"] in {"plan_1f", "plan_2_4f", "plan_5f"}:
            audited_any_plan = True
            claimed_plan_union.update(rep.get("claimed_floors") or ())
        sheet_reports[key] = rep
        cross_issues.extend(rep["issues"])

    expected_plan_keys = [str(s["sheet_key"]) for s in planned_specs if s.get("is_plan")]
    if audited_any_plan and all(pk in req_keys for pk in expected_plan_keys) and not missing_sheets:
        model_fl_set_all = set(floors_sorted)
        if claimed_plan_union != model_fl_set_all:
            cross_issues.append(
                {
                    "code": "HVAC_SHEET_FLOOR_MISMATCH",
                    "severity": "error",
                    "claimed_floors_union": sorted(claimed_plan_union),
                    "model_floors": sorted(model_fl_set_all),
                    "message": (
                        f"全套供暖平面图读回楼层集合 {sorted(claimed_plan_union)} 与输入模型楼层集合 "
                        f"{sorted(model_fl_set_all)} 不一致"
                    ),
                }
            )

    # Cross-sheet & model parity checks: radiator section counts (片) and total heat load (kW)
    def _sum_group_sections_expr(expr: str) -> int:
        return sum(int(tok) for tok in expr.split("+") if tok.isdigit())

    plan_callout_re = re.compile(
        r"^(?:\[[^\]]+\]|走廊[^:：]*|[0-9~～\-]+F)\s*[:：]?\s*(\d+(?:\+\d+)*)片(?:\([^)]*\))?$"
    )
    plan_note_sec_re = re.compile(r"本层共布置散热器\s*\d+\s*组[、,，]\s*合计\s*(\d+)\s*片")
    axon_callout_re = re.compile(r"^廊?(\d+(?:\+\d+)*)片$")
    axon_note_sec_re = re.compile(r"全楼共计\s*\d+\s*组[、,，]\s*(\d+)\s*片")
    total_heat_load_re = re.compile(
        r"总热负荷\s*(?:Q\s*[=:：]\s*|[:：=]\s*)?(\d+(?:\.\d+)?)\s*kW",
        flags=re.IGNORECASE,
    )
    bare_cell_q_re = re.compile(
        r"^\s*Q\s*[=:：]\s*(\d+(?:\.\d+)?)\s*kW(?:\s*[;；,，]\s*G\s*[=:：]|\s*$)",
        flags=re.IGNORECASE,
    )

    exp_sec_all = sum(int(r.total_sections) for r in model.radiators)
    exp_q_kw = float(model.effective_heat_load_kw())
    sheet_kw_values: dict[str, list[float]] = {}

    for key, path in effective_dxfs.items():
        p_obj = Path(path)
        if not p_obj.is_file():
            continue
        doc_s = opened_docs.get(key)
        if doc_s is None:
            try:
                doc_s = ezdxf.readfile(p_obj)
            except Exception:
                continue
        s_texts = [str(t["text"] or "").strip() for t in _collect_doc_texts(doc_s)]
        s_joined = "\n".join(s_texts)

        if key in exp_sec_by_plan_key:
            exp_flr_secs = exp_sec_by_plan_key[key]
            if exp_flr_secs > 0:
                callout_secs = [
                    _sum_group_sections_expr(m.group(1))
                    for txt in s_texts
                    if (m := plan_callout_re.match(txt)) is not None
                ]
                if callout_secs and sum(callout_secs) != exp_flr_secs:
                    cross_issues.append(
                        {
                            "code": "HVAC_CROSS_SHEET_RADIATOR_SECTIONS_MISMATCH",
                            "severity": "error",
                            "sheet_key": key,
                            "drawn_sections": sum(callout_secs),
                            "expected_sections": exp_flr_secs,
                            "message": (
                                f"{p_obj.name} ({key}): 平面散热器标注总片数 ({sum(callout_secs)} 片) "
                                f"与计算模型/统计表 ({exp_flr_secs} 片) 不一致"
                            ),
                        }
                    )
                m_pnote = plan_note_sec_re.search(s_joined)
                if m_pnote and int(m_pnote.group(1)) != exp_flr_secs:
                    cross_issues.append(
                        {
                            "code": "HVAC_CROSS_SHEET_RADIATOR_SECTIONS_MISMATCH",
                            "severity": "error",
                            "sheet_key": key,
                            "drawn_sections": int(m_pnote.group(1)),
                            "expected_sections": exp_flr_secs,
                            "message": (
                                f"{p_obj.name} ({key}): 图面说明合计片数 ({int(m_pnote.group(1))} 片) "
                                f"与模型 ({exp_flr_secs} 片) 不一致"
                            ),
                        }
                    )
        elif key == "axonometric" and exp_sec_all > 0:
            axon_secs = [
                _sum_group_sections_expr(m.group(1))
                for txt in s_texts
                if (m := axon_callout_re.match(txt)) is not None
            ]
            if axon_secs and sum(axon_secs) != exp_sec_all:
                cross_issues.append(
                    {
                        "code": "HVAC_CROSS_SHEET_RADIATOR_SECTIONS_MISMATCH",
                        "severity": "error",
                        "sheet_key": key,
                        "drawn_sections": sum(axon_secs),
                        "expected_sections": exp_sec_all,
                        "message": (
                            f"{p_obj.name} (axonometric): 系统轴测图散热器标注总片数 ({sum(axon_secs)} 片) "
                            f"与全楼模型总片数 ({exp_sec_all} 片) 不一致"
                        ),
                    }
                )
            m_anote = axon_note_sec_re.search(s_joined)
            if m_anote and int(m_anote.group(1)) != exp_sec_all:
                cross_issues.append(
                    {
                        "code": "HVAC_CROSS_SHEET_RADIATOR_SECTIONS_MISMATCH",
                        "severity": "error",
                        "sheet_key": key,
                        "drawn_sections": int(m_anote.group(1)),
                        "expected_sections": exp_sec_all,
                        "message": (
                            f"{p_obj.name} (axonometric): 轴测说明全楼总片数 ({int(m_anote.group(1))} 片) "
                            f"与模型 ({exp_sec_all} 片) 不一致"
                        ),
                    }
                )

        if key in {"axonometric", "notes_schedule"}:
            found_kws: list[float] = []
            for txt_item in s_texts:
                for m_tot in total_heat_load_re.finditer(txt_item):
                    found_kws.append(float(m_tot.group(1)))
                m_cell = bare_cell_q_re.match(txt_item)
                if m_cell is not None:
                    found_kws.append(float(m_cell.group(1)))
            if found_kws:
                sheet_kw_values[key] = found_kws
                if exp_q_kw > 0.0:
                    tol_kw = max(0.5, 0.05 * exp_q_kw)
                    bad_kws = [v for v in found_kws if abs(v - exp_q_kw) > tol_kw]
                    if bad_kws:
                        cross_issues.append(
                            {
                                "code": "HVAC_CROSS_SHEET_HEAT_LOAD_MISMATCH",
                                "severity": "error",
                                "sheet_key": key,
                                "drawn_heat_load_kw": bad_kws[0],
                                "expected_heat_load_kw": exp_q_kw,
                                "message": (
                                    f"{p_obj.name} ({key}): 图面总热负荷 ({bad_kws[0]:g} kW) "
                                    f"与模型设计热负荷 ({exp_q_kw:g} kW) 不一致"
                                ),
                            }
                        )

    if len(sheet_kw_values) >= 2:
        all_drawn_kws = [v for vals in sheet_kw_values.values() for v in vals]
        if max(all_drawn_kws) - min(all_drawn_kws) > 0.5:
            cross_issues.append(
                {
                    "code": "HVAC_CROSS_SHEET_HEAT_LOAD_MISMATCH",
                    "severity": "error",
                    "sheet_kw_values": sheet_kw_values,
                    "message": (
                        f"跨图总热负荷不一致：各图纸标注 kW 极差过大 ({min(all_drawn_kws):g} kW vs {max(all_drawn_kws):g} kW)"
                    ),
                }
            )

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
        "overall_passed": len(errors) == 0 and bool(sheet_dxfs),
        "error_count": len(errors),
        "warning_count": len(warnings_list),
        "missing_sheets": missing_sheets,
        "original_dwg_intact": orig_dwg_intact,
        "unverified_segments": topo_res.get("unverified_segments", []),
        "hydraulic_verification_status": topo_res.get("hydraulic_verification_status", "verified"),
        "topology_validation": topo_res,
        "sheets": sheet_reports,
        "issues": cross_issues,
    }
