"""Check results pinned to drawing coordinates (``cad-process-checks/v1``).

Every finding carries a box in drawing millimetres, the involved handles and the
journal stage that produced it, so a UI can draw it on the canvas and a replay can
reveal it when its stage appears. The report also states what was checked and passed
and, explicitly, what was *not* checked, so a clean canvas is never mistaken for an
engineering approval.
"""

from __future__ import annotations

from datetime import datetime, timezone
from math import atan2, ceil, cos, degrees, hypot, radians, sin
from pathlib import Path
import re
from typing import Any

import ezdxf

from cad_skill_core.revision.common import sha256_file

CHECKS_SCHEMA = "cad-process-checks/v1"

DEFAULT_CROSSING_IGNORE_LAYERS = frozenset(
    {"BORDER", "FRAME", "TITLE", "TITLEBLOCK", "TABLE", "BOM", "HATCH", "GRID", "DIM", "DIMS", "CENTER", "AXIS", "HIDDEN"}
)
ELECTRICAL_CROSSING_LAYERS = frozenset(
    {"WIRE", "WIRES", "BUS", "BUSBAR", "DC_BUS", "CONDUCTOR", "FEEDER", "SLD_WIRE", "SLD_BUS"}
)
ELECTRICAL_SLD_DOMAINS = frozenset({"electrical", "electrical_sld", "sld"})
_JUNCTION_MAX_RADIUS = 1.6
_JUNCTION_TOL = 0.8
_MAX_MARKERS_PER_KIND = 60

_DEFAULT_NOT_CHECKED: tuple[dict[str, str], ...] = (
    {
        "item": "电气/结构语义正确性",
        "reason": "只做了几何启发式检查（交叉、文字重叠、阶段完整性），没有做拓扑连通或工程计算复核。",
    },
    {
        "item": "原生 CAD 重开与可编辑性",
        "reason": "过程检查只读 DXF；原生 DWG 重开、夹点行为需运行 delivery 分级验收。",
    },
    {
        "item": "制图标准逐条符合性",
        "reason": "线宽、字体、图幅等标准条款请看评分 (rubric) 与分级验收报告。",
    },
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _is_cjk(ch: str) -> bool:
    o = ord(ch)
    return o >= 0x2E80


def _normalize_dxf_special_codes(text: str) -> str:
    """Collapse AutoCAD single-line TEXT control sequences (%%c/%%p/%%d/%%u/%%o) to displayed glyphs."""
    s = re.sub(r"%%c", "⌀", text, flags=re.IGNORECASE)
    s = re.sub(r"%%p", "±", s, flags=re.IGNORECASE)
    s = re.sub(r"%%d", "°", s, flags=re.IGNORECASE)
    s = re.sub(r"%%[ou]", "", s, flags=re.IGNORECASE)
    return s


def _strip_mtext_formatting(raw: str) -> str:
    """Convert raw AutoCAD MTEXT content into displayed multi-line plain text."""
    s = raw.replace("\r\n", "\n").replace("\r", "\n")
    s = re.sub(r"\\[Pp]", "\n", s)
    s = re.sub(r"\\~", " ", s)
    s = re.sub(r"\\S([^;^#/]*)[#^/]([^;]*);", r"\1/\2", s)
    s = re.sub(r"\\[fFhHwWcCtTqQaApP][^;]*;", "", s)
    s = re.sub(r"\\[OoLlKk]", "", s)
    s = s.replace("{", "").replace("}", "")
    return _normalize_dxf_special_codes(s)


def _line_visual_width(line: str, char_h: float, width_factor: float = 1.0) -> float:
    return sum((1.0 if _is_cjk(c) else 0.6) * char_h for c in line) * width_factor


def _rotate_rect_corners(
    ax: float,
    ay: float,
    lx0: float,
    ly0: float,
    lx1: float,
    ly1: float,
    rot_deg: float,
) -> tuple[list[tuple[float, float]], list[float]]:
    ang = radians(rot_deg)
    ca, sa = cos(ang), sin(ang)
    local_pts = [(lx0, ly0), (lx1, ly0), (lx1, ly1), (lx0, ly1)]
    corners = [(ax + lx * ca - ly * sa, ay + lx * sa + ly * ca) for lx, ly in local_pts]
    xs = [p[0] for p in corners]
    ys = [p[1] for p in corners]
    return corners, [min(xs), min(ys), max(xs), max(ys)]


def _text_obb(ent: Any) -> tuple[list[tuple[float, float]], list[float], str] | None:
    """Compute `(rotated_corners_ccw, aabb_4, plain_text)` for `TEXT` (any rotation) and `MTEXT` (`\\P` multiline)."""
    dt = ent.dxftype()
    if dt == "TEXT":
        raw_txt = str(ent.dxf.get("text", "") or "").strip()
        if not raw_txt:
            return None
        txt = _normalize_dxf_special_codes(raw_txt).strip()
        if not txt:
            return None
        h = abs(float(ent.dxf.get("height", 2.5) or 2.5))
        if h <= 1e-6:
            return None
        width_factor = abs(float(ent.dxf.get("width", 1.0) or 1.0))
        w = _line_visual_width(txt, h, width_factor)
        rot = float(ent.dxf.get("rotation", 0.0) or 0.0) % 360.0
        halign = int(ent.dxf.get("halign", 0))
        valign = int(ent.dxf.get("valign", 0))
        try:
            _align_enum, p1, p2 = ent.get_placement()
            if halign in (3, 5) and p1 is not None and p2 is not None:
                dx = float(p2.x) - float(p1.x)
                dy = float(p2.y) - float(p1.y)
                span_w = hypot(dx, dy)
                if span_w > 1e-6:
                    w = span_w
                    rot = degrees(atan2(dy, dx)) % 360.0
                ax, ay = float(p1.x), float(p1.y)
                corners, aabb = _rotate_rect_corners(ax, ay, 0.0, -0.15 * h, w, 0.85 * h, rot)
                return corners, aabb, txt
            anchor = p1 if p1 is not None else ent.dxf.insert
            ax, ay = float(anchor.x), float(anchor.y)
        except Exception:
            anchor = (
                ent.dxf.get("align_point")
                if (halign != 0 or valign != 0) and ent.dxf.hasattr("align_point")
                else ent.dxf.insert
            )
            ax, ay = float(anchor.x), float(anchor.y)

        if halign in (1, 4):
            lx0 = -0.5 * w
        elif halign == 2:
            lx0 = -w
        else:
            lx0 = 0.0
        if valign == 2 or halign == 4:
            ly0 = -0.5 * h
        elif valign == 3:
            ly0 = -h
        elif valign == 1:
            ly0 = -0.2 * h
        else:
            ly0 = -0.15 * h
        corners, aabb = _rotate_rect_corners(ax, ay, lx0, ly0, lx0 + w, ly0 + h, rot)
        return corners, aabb, txt

    if dt == "MTEXT":
        raw_m = str(ent.text if hasattr(ent, "text") else ent.dxf.get("text", "") or "")
        plain = _strip_mtext_formatting(raw_m).strip()
        if not plain and hasattr(ent, "plain_text"):
            try:
                plain = _normalize_dxf_special_codes(str(ent.plain_text())).strip()
            except Exception:
                plain = ""
        if not plain:
            return None
        h = abs(float(ent.dxf.get("char_height", 2.5) or 2.5))
        if h <= 1e-6:
            return None
        col_w = abs(float(ent.dxf.get("width", 0.0) or 0.0))
        raw_lines = plain.split("\n")
        line_widths: list[float] = []
        visual_line_count = 0
        for ln in raw_lines:
            lw = _line_visual_width(ln, h, 1.0)
            if col_w > h and lw > col_w:
                wraps = max(1, int(ceil(lw / col_w)))
                visual_line_count += wraps
                line_widths.append(col_w)
            else:
                visual_line_count += 1
                line_widths.append(lw)
        total_w = max(line_widths, default=0.0)
        if total_w <= 1e-6:
            return None
        ls_factor = abs(float(ent.dxf.get("line_spacing_factor", 1.0) or 1.0))
        line_step = 1.35 * ls_factor * h
        total_h = h + max(0, visual_line_count - 1) * line_step

        ins = ent.dxf.get("insert", (0.0, 0.0, 0.0))
        ax, ay = float(ins.x), float(ins.y)
        try:
            rot = float(ent.get_rotation()) % 360.0
        except Exception:
            rot = float(ent.dxf.get("rotation", 0.0) or 0.0) % 360.0

        att = int(ent.dxf.get("attachment_point", 1) or 1)
        att_clamped = min(max(att, 1), 9)
        h_col = (att_clamped - 1) % 3  # 0: Left, 1: Center, 2: Right
        v_row = (att_clamped - 1) // 3  # 0: Top, 1: Middle, 2: Bottom
        if h_col == 1:
            lx0 = -0.5 * total_w
        elif h_col == 2:
            lx0 = -total_w
        else:
            lx0 = 0.0
        if v_row == 0:
            ly0 = -total_h
        elif v_row == 1:
            ly0 = -0.5 * total_h
        else:
            ly0 = 0.0
        disp_summary = " / ".join(s.strip() for s in raw_lines if s.strip())
        corners, aabb = _rotate_rect_corners(ax, ay, lx0, ly0, lx0 + total_w, ly0 + total_h, rot)
        return corners, aabb, disp_summary

    return None


def _text_box(ent: Any) -> list[float] | None:
    """Return the 2D bounding box `[xmin, ymin, xmax, ymax]` for a `TEXT` (including rotated) or `MTEXT` entity."""
    obb = _text_obb(ent)
    return obb[1] if obb is not None else None


def _overlap_ratio(a: list[float], b: list[float]) -> float:
    ix = min(a[2], b[2]) - max(a[0], b[0])
    iy = min(a[3], b[3]) - max(a[1], b[1])
    if ix <= 0 or iy <= 0:
        return 0.0
    area_a = (a[2] - a[0]) * (a[3] - a[1])
    area_b = (b[2] - b[0]) * (b[3] - b[1])
    smaller = max(min(area_a, area_b), 1e-9)
    return (ix * iy) / smaller


def _poly_area_abs(pts: list[tuple[float, float]]) -> float:
    if len(pts) < 3:
        return 0.0
    acc = 0.0
    for i in range(len(pts)):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % len(pts)]
        acc += x1 * y2 - x2 * y1
    return 0.5 * abs(acc)


def _clip_convex_polygons(
    subject: list[tuple[float, float]],
    clip: list[tuple[float, float]],
) -> list[tuple[float, float]]:
    """Clip `subject` against CCW convex polygon `clip` via Sutherland-Hodgman."""
    output = list(subject)
    n_c = len(clip)
    for i in range(n_c):
        if not output:
            break
        cx1, cy1 = clip[i]
        cx2, cy2 = clip[(i + 1) % n_c]
        ex, ey = cx2 - cx1, cy2 - cy1
        inp = output
        output = []
        s_pt = inp[-1]
        s_in = ex * (s_pt[1] - cy1) - ey * (s_pt[0] - cx1) >= -1e-9
        for e_pt in inp:
            e_in = ex * (e_pt[1] - cy1) - ey * (e_pt[0] - cx1) >= -1e-9
            if e_in:
                if not s_in:
                    dx, dy = e_pt[0] - s_pt[0], e_pt[1] - s_pt[1]
                    denom = ex * dy - ey * dx
                    if abs(denom) > 1e-12:
                        t = (ex * (cy1 - s_pt[1]) - ey * (cx1 - s_pt[0])) / denom
                        output.append((s_pt[0] + t * dx, s_pt[1] + t * dy))
                output.append(e_pt)
            elif s_in:
                dx, dy = e_pt[0] - s_pt[0], e_pt[1] - s_pt[1]
                denom = ex * dy - ey * dx
                if abs(denom) > 1e-12:
                    t = (ex * (cy1 - s_pt[1]) - ey * (cx1 - s_pt[0])) / denom
                    output.append((s_pt[0] + t * dx, s_pt[1] + t * dy))
            s_pt = e_pt
            s_in = e_in
    return output


def _obb_overlap_ratio(
    corners_a: list[tuple[float, float]],
    aabb_a: list[float],
    corners_b: list[tuple[float, float]],
    aabb_b: list[float],
) -> float:
    if _overlap_ratio(aabb_a, aabb_b) <= 0.0:
        return 0.0
    inter_poly = _clip_convex_polygons(corners_a, corners_b)
    if len(inter_poly) < 3:
        return 0.0
    inter_area = _poly_area_abs(inter_poly)
    if inter_area <= 1e-9:
        return 0.0
    smaller = max(min(_poly_area_abs(corners_a), _poly_area_abs(corners_b)), 1e-9)
    return inter_area / smaller


def _axis_segments(
    msp: Any,
    ignore_layers: frozenset[str],
    *,
    only_layers: frozenset[str] | None = None,
) -> list[tuple[str, str, float, float, float, float]]:
    """Extract 2D conductor/line segments from `LINE`, `LWPOLYLINE`, and 2D `POLYLINE` entities."""
    out: list[tuple[str, str, float, float, float, float]] = []
    for ent in msp:
        dt = ent.dxftype()
        if dt not in {"LINE", "LWPOLYLINE", "POLYLINE"}:
            continue
        layer = str(ent.dxf.get("layer", "0") or "0")
        lyr_up = layer.upper()
        if lyr_up in ignore_layers:
            continue
        if only_layers is not None and lyr_up not in only_layers:
            continue
        eh = str(ent.dxf.handle).upper()
        if dt == "LINE":
            s, e = ent.dxf.start, ent.dxf.end
            x1, y1, x2, y2 = float(s.x), float(s.y), float(e.x), float(e.y)
            if hypot(x2 - x1, y2 - y1) > 1e-6:
                out.append((eh, layer, x1, y1, x2, y2))
        elif dt == "LWPOLYLINE":
            pts = [(float(p[0]), float(p[1])) for p in ent.get_points("xy")]
            for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
                if hypot(x2 - x1, y2 - y1) > 1e-6:
                    out.append((eh, layer, x1, y1, x2, y2))
            if bool(ent.closed) and len(pts) >= 3:
                x1, y1 = pts[-1]
                x2, y2 = pts[0]
                if hypot(x2 - x1, y2 - y1) > 1e-6:
                    out.append((eh, layer, x1, y1, x2, y2))
        elif dt == "POLYLINE":
            if getattr(ent, "is_poly_face_mesh", False) or getattr(ent, "is_polygon_mesh", False):
                continue
            pts = [(float(v.dxf.location.x), float(v.dxf.location.y)) for v in ent.vertices]
            for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
                if hypot(x2 - x1, y2 - y1) > 1e-6:
                    out.append((eh, layer, x1, y1, x2, y2))
            if bool(ent.is_closed) and len(pts) >= 3:
                x1, y1 = pts[-1]
                x2, y2 = pts[0]
                if hypot(x2 - x1, y2 - y1) > 1e-6:
                    out.append((eh, layer, x1, y1, x2, y2))
    return out


def _find_crossings(
    segments: list[tuple[str, str, float, float, float, float]],
) -> list[tuple[float, float, str, str]]:
    """Find strict interior 2D crossings across `LINE`, `LWPOLYLINE`, and `POLYLINE` segments."""
    found: list[tuple[float, float, str, str]] = []
    seen_crossings: set[tuple[float, float, str, str]] = set()
    eps = 1e-5
    n_seg = len(segments)
    for i in range(n_seg):
        h1, _l1, ax, ay, bx, by = segments[i]
        min_ax, max_ax = (ax, bx) if ax <= bx else (bx, ax)
        min_ay, max_ay = (ay, by) if ay <= by else (by, ay)
        dx1, dy1 = bx - ax, by - ay
        len1 = hypot(dx1, dy1)
        if len1 <= eps:
            continue
        for j in range(i + 1, n_seg):
            h2, _l2, cx, cy, dx, dy = segments[j]
            min_cx, max_cx = (cx, dx) if cx <= dx else (dx, cx)
            if max_ax < min_cx + eps or max_cx < min_ax + eps:
                continue
            min_cy, max_cy = (cy, dy) if cy <= dy else (dy, cy)
            if max_ay < min_cy + eps or max_cy < min_ay + eps:
                continue
            dx2, dy2 = dx - cx, dy - cy
            len2 = hypot(dx2, dy2)
            if len2 <= eps:
                continue
            denom = dx1 * dy2 - dy1 * dx2
            if abs(denom) <= 1e-7 * len1 * len2:
                continue
            rx, ry = cx - ax, cy - ay
            t = (rx * dy2 - ry * dx2) / denom
            u = (rx * dy1 - ry * dx1) / denom
            t_margin = max(1e-6, eps / len1)
            u_margin = max(1e-6, eps / len2)
            if t_margin < t < 1.0 - t_margin and u_margin < u < 1.0 - u_margin:
                px = round(ax + t * dx1, 3)
                py = round(ay + t * dy1, 3)
                pair_k = (px, py, min(h1, h2), max(h1, h2))
                if pair_k not in seen_crossings:
                    seen_crossings.add(pair_k)
                    found.append((px, py, h1, h2))
    return found


def build_check_markers(
    dxf_path: Path | str,
    journal: dict[str, Any] | None = None,
    *,
    text_checks: dict[str, dict[str, Any]] | None = None,
    crossing_ignore_layers: frozenset[str] = DEFAULT_CROSSING_IGNORE_LAYERS,
    extra_not_checked: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Return check markers (with stage ids), passed checks and explicit not-checked items."""

    resolved = Path(dxf_path).resolve(strict=True)
    doc = ezdxf.readfile(resolved)
    msp = doc.modelspace()

    handle_stage: dict[str, str] = {}
    stage_titles: dict[str, str] = {}
    if journal:
        for st in journal.get("stages", []):
            stage_titles[st["id"]] = st.get("title", st["id"])
            for h in st.get("handles", []):
                handle_stage[str(h).upper()] = st["id"]

    def stage_of(handles: list[str]) -> str | None:
        ids = [handle_stage[h] for h in handles if h in handle_stage]
        if not ids:
            return None
        # The finding becomes visible once its latest contributing stage is drawn.
        order = {sid: i for i, sid in enumerate(stage_titles)}
        return max(ids, key=lambda sid: order.get(sid, -1))

    markers: list[dict[str, Any]] = []
    passed: list[dict[str, Any]] = []

    # 1. Structural audit
    auditor = doc.audit()
    if auditor.has_errors:
        markers.append(
            {
                "kind": "dxf_audit",
                "severity": "error",
                "message_zh": f"DXF 结构审计发现 {len(auditor.errors)} 个错误",
                "box": None,
                "handles": [],
                "stage_id": None,
            }
        )
    else:
        passed.append({"item": "DXF 结构审计", "detail": "ezdxf audit 0 错误"})

    # 2. Wire crossings without a junction dot (restricted to electrical SLD domain or electrical wire/bus layers)
    domain_norm = str((journal or {}).get("domain", "") or "").strip().lower()
    is_elec_domain = domain_norm in ELECTRICAL_SLD_DOMAINS
    cand_segments = _axis_segments(
        msp,
        crossing_ignore_layers,
        only_layers=None if is_elec_domain else ELECTRICAL_CROSSING_LAYERS,
    )
    unmarked: list[tuple[float, float, str, str]] = []
    if is_elec_domain or cand_segments:
        junctions = [
            (float(e.dxf.center.x), float(e.dxf.center.y))
            for e in msp
            if e.dxftype() == "CIRCLE" and float(e.dxf.radius) <= _JUNCTION_MAX_RADIUS
        ]
        crossings = _find_crossings(cand_segments)
        unmarked = [
            c
            for c in crossings
            if not any(abs(c[0] - jx) <= _JUNCTION_TOL and abs(c[1] - jy) <= _JUNCTION_TOL for jx, jy in junctions)
        ]
        for x, y, h1, h2 in unmarked[:_MAX_MARKERS_PER_KIND]:
            markers.append(
                {
                    "kind": "crossing_without_junction",
                    "severity": "warn",
                    "message_zh": "线路交叉处没有接点：确认是跨越还是漏画连接",
                    "box": [x - 1.5, y - 1.5, x + 1.5, y + 1.5],
                    "point": [x, y],
                    "handles": [h1, h2],
                    "stage_id": stage_of([h1, h2]),
                }
            )
        if crossings and not unmarked:
            passed.append({"item": "线路交叉", "detail": f"{len(crossings)} 处交叉均有接点"})
        elif not crossings:
            passed.append({"item": "线路交叉", "detail": "未发现无接点的正交交叉"})

    # 3. Text overlaps (`TEXT` with arbitrary rotation + multi-line `MTEXT`)
    boxes: list[tuple[str, list[tuple[float, float]], list[float], str]] = []
    for ent in msp:
        obb = _text_obb(ent)
        if obb is not None:
            corners_i, aabb_i, disp_i = obb
            boxes.append((str(ent.dxf.handle).upper(), corners_i, aabb_i, disp_i))
    overlaps = 0
    for i in range(len(boxes)):
        hi, ci, bi, ti = boxes[i]
        for j in range(i + 1, len(boxes)):
            hj, cj, bj, tj = boxes[j]
            if _obb_overlap_ratio(ci, bi, cj, bj) > 0.15:
                overlaps += 1
                if overlaps > _MAX_MARKERS_PER_KIND:
                    continue
                markers.append(
                    {
                        "kind": "text_overlap",
                        "severity": "warn",
                        "message_zh": f"文字重叠：「{ti[:12]}」与「{tj[:12]}」",
                        "box": [
                            round(min(bi[0], bj[0]), 3),
                            round(min(bi[1], bj[1]), 3),
                            round(max(bi[2], bj[2]), 3),
                            round(max(bi[3], bj[3]), 3),
                        ],
                        "handles": [hi, hj],
                        "stage_id": stage_of([hi, hj]),
                    }
                )
    if boxes and overlaps == 0:
        passed.append({"item": "文字重叠", "detail": f"{len(boxes)} 条文字/多行文字无重叠（含旋转角与换行包围盒）"})

    # 4. Text expectations from domain audits (no position: listed, not pinned)
    for pattern, res in (text_checks or {}).items():
        ok = bool(res.get("ok"))
        item = f"文字「{pattern}」出现 {res.get('actual')} 次（期望 {res.get('expected')}）"
        if ok:
            passed.append({"item": "数量核对", "detail": item})
        else:
            markers.append(
                {
                    "kind": "text_expectation",
                    "severity": "error",
                    "message_zh": item,
                    "box": None,
                    "handles": [],
                    "stage_id": None,
                }
            )

    # 5. Journal completeness
    if journal:
        cov = journal.get("coverage", {})
        if journal.get("inferred"):
            passed.append({"item": "步骤日志", "detail": "无生成时日志，阶段为按图层推断"})
        elif cov.get("uncovered", 0) == 0 and cov.get("dropped_handles", 0) == 0:
            passed.append(
                {"item": "步骤日志完整性", "detail": f"{cov.get('total', 0)} 个图元全部归入 {journal.get('stage_count')} 个阶段"}
            )
        else:
            markers.append(
                {
                    "kind": "journal_coverage",
                    "severity": "info",
                    "message_zh": f"步骤日志有 {cov.get('uncovered', 0)} 个图元未归入阶段",
                    "box": None,
                    "handles": [],
                    "stage_id": None,
                }
            )

    for i, m in enumerate(markers):
        m["id"] = f"m{i + 1:02d}"
        if m.get("stage_id"):
            m["stage_title"] = stage_titles.get(m["stage_id"])

    sev_counts = {"error": 0, "warn": 0, "info": 0}
    for m in markers:
        sev_counts[m["severity"]] = sev_counts.get(m["severity"], 0) + 1
    return {
        "schema": CHECKS_SCHEMA,
        "created_at": _utc_now(),
        "dxf_name": resolved.name,
        "dxf_sha256": sha256_file(resolved),
        "summary": {
            "markers": len(markers),
            "pinned": sum(1 for m in markers if m.get("box")),
            **sev_counts,
            "passed": len(passed),
            "truncated": {
                "crossing_without_junction": max(0, len(unmarked) - _MAX_MARKERS_PER_KIND),
                "text_overlap": max(0, overlaps - _MAX_MARKERS_PER_KIND),
            },
        },
        "markers": markers,
        "passed": passed,
        "not_checked": [*_DEFAULT_NOT_CHECKED, *(extra_not_checked or [])],
    }
