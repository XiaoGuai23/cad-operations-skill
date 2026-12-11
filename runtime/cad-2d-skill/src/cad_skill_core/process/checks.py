"""Check results pinned to drawing coordinates (``cad-process-checks/v1``).

Every finding carries a box in drawing millimetres, the involved handles and the
journal stage that produced it, so a UI can draw it on the canvas and a replay can
reveal it when its stage appears. The report also states what was checked and passed
and, explicitly, what was *not* checked, so a clean canvas is never mistaken for an
engineering approval.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from math import atan2, ceil, cos, degrees, hypot, pi, radians, sin, sqrt, tau
from pathlib import Path
import re
from typing import Any

import ezdxf
from ezdxf.math import bulge_to_arc

from cad_skill_core.revision.common import sha256_file

from .netlist import (
    PID_NETLIST_SCHEMA,
    PID_VERIFICATION_SCHEMA,
    extract_pid_netlist,
    verify_pid_netlist,
)

CHECKS_SCHEMA = "cad-process-checks/v1"

DEFAULT_CROSSING_IGNORE_LAYERS = frozenset(
    {"BORDER", "FRAME", "TITLE", "TITLEBLOCK", "TABLE", "BOM", "HATCH", "GRID", "DIM", "DIMS", "CENTER", "AXIS", "HIDDEN"}
)
ELECTRICAL_CROSSING_LAYERS = frozenset(
    {"WIRE", "WIRES", "BUS", "BUSBAR", "DC_BUS", "CONDUCTOR", "FEEDER", "SLD_WIRE", "SLD_BUS"}
)
ELECTRICAL_SLD_DOMAINS = frozenset({"electrical", "electrical_sld", "sld"})
PID_NETLIST_DOMAINS = frozenset({"pid", "p&id", "pid_netlist", "process_pid", "piping_and_instrumentation"})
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


@dataclass(frozen=True, slots=True)
class _WirePrimitive:
    kind: str  # "line" | "arc"
    handle: str
    layer: str
    x1: float
    y1: float
    x2: float
    y2: float
    aabb: tuple[float, float, float, float]
    cx: float = 0.0
    cy: float = 0.0
    radius: float = 0.0
    start_rad: float = 0.0
    ccw_sweep_rad: float = 0.0
    is_jumper_bridge: bool = False
    prev_xy: tuple[float, float] | None = None


def _ccw_angle_delta(a_from: float, a_to: float) -> float:
    return (a_to - a_from) % tau


def _arc_aabb(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    cx: float,
    cy: float,
    r: float,
    start_rad: float,
    sweep_rad: float,
) -> tuple[float, float, float, float]:
    xs = [x1, x2]
    ys = [y1, y2]
    for card_ang, px, py in (
        (0.0, cx + r, cy),
        (0.5 * pi, cx, cy + r),
        (pi, cx - r, cy),
        (1.5 * pi, cx, cy - r),
    ):
        if _ccw_angle_delta(start_rad, card_ang) <= sweep_rad + 1e-9:
            xs.append(px)
            ys.append(py)
    return (min(xs), min(ys), max(xs), max(ys))


def _make_arc_primitive(
    handle: str,
    layer: str,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    bulge: float,
    *,
    has_aligned_neighbor: bool,
) -> _WirePrimitive:
    chord = hypot(x2 - x1, y2 - y1)
    center, sa, ea, r_val = bulge_to_arc((x1, y1), (x2, y2), bulge)
    r = float(r_val)
    cx, cy = float(center.x), float(center.y)
    sa_f = float(sa) % tau
    sweep = _ccw_angle_delta(sa_f, float(ea))
    if sweep <= 1e-7:
        sweep = min(tau - 1e-6, abs(4.0 * atan2(abs(bulge), 1.0)))
    is_jmp = bool(
        has_aligned_neighbor
        and 0.20 <= abs(bulge) <= 1.05
        and sweep <= (pi + 0.10)
        and 0.4 <= chord <= 24.0
        and r <= 15.0
    )
    aabb = _arc_aabb(x1, y1, x2, y2, cx, cy, r, sa_f, sweep)
    return _WirePrimitive(
        kind="arc",
        handle=handle,
        layer=layer,
        x1=x1,
        y1=y1,
        x2=x2,
        y2=y2,
        aabb=aabb,
        cx=cx,
        cy=cy,
        radius=r,
        start_rad=sa_f,
        ccw_sweep_rad=sweep,
        is_jumper_bridge=is_jmp,
    )


def _extract_wire_primitives(
    msp: Any,
    ignore_layers: frozenset[str],
    *,
    only_layers: frozenset[str] | None = None,
) -> list[_WirePrimitive]:
    """Extract 2D line & true circular-arc primitives from `LINE`, `ARC`, `LWPOLYLINE`, and 2D `POLYLINE` entities."""
    raw_items: list[_WirePrimitive] = []
    straight_endpoints: list[tuple[float, float, float, float]] = []

    for ent in msp:
        dt = ent.dxftype()
        if dt not in {"LINE", "ARC", "LWPOLYLINE", "POLYLINE", "SPLINE", "ELLIPSE"}:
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
                raw_items.append(
                    _WirePrimitive(
                        kind="line",
                        handle=eh,
                        layer=layer,
                        x1=x1,
                        y1=y1,
                        x2=x2,
                        y2=y2,
                        aabb=(min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)),
                    )
                )
                straight_endpoints.append((x1, y1, x2, y2))
        elif dt == "ARC":
            r = float(ent.dxf.get("radius", 0.0) or 0.0)
            if r <= 1e-6:
                continue
            c_ocs = ent.dxf.center
            sa_ocs = radians(float(ent.dxf.get("start_angle", 0.0) or 0.0))
            ea_ocs = radians(float(ent.dxf.get("end_angle", 0.0) or 0.0))
            sweep_ocs = _ccw_angle_delta(sa_ocs, ea_ocs)
            if sweep_ocs <= 1e-6:
                continue
            ocs = ent.ocs()
            ext_z = float(ent.dxf.get("extrusion", (0.0, 0.0, 1.0))[2])
            c_wcs = ocs.to_wcs((float(c_ocs.x), float(c_ocs.y), float(c_ocs.z)))
            p1_wcs = ocs.to_wcs(
                (float(c_ocs.x) + r * cos(sa_ocs), float(c_ocs.y) + r * sin(sa_ocs), float(c_ocs.z))
            )
            p2_wcs = ocs.to_wcs(
                (float(c_ocs.x) + r * cos(ea_ocs), float(c_ocs.y) + r * sin(ea_ocs), float(c_ocs.z))
            )
            cx, cy = float(c_wcs.x), float(c_wcs.y)
            x1, y1 = float(p1_wcs.x), float(p1_wcs.y)
            x2, y2 = float(p2_wcs.x), float(p2_wcs.y)
            if ext_z < -0.5:
                sa_wcs = atan2(y2 - cy, x2 - cx) % tau
            else:
                sa_wcs = atan2(y1 - cy, x1 - cx) % tau
            aabb = _arc_aabb(x1, y1, x2, y2, cx, cy, r, sa_wcs, sweep_ocs)
            raw_items.append(
                _WirePrimitive(
                    kind="arc",
                    handle=eh,
                    layer=layer,
                    x1=x1,
                    y1=y1,
                    x2=x2,
                    y2=y2,
                    aabb=aabb,
                    cx=cx,
                    cy=cy,
                    radius=r,
                    start_rad=sa_wcs,
                    ccw_sweep_rad=sweep_ocs,
                    is_jumper_bridge=False,
                )
            )
        elif dt in {"LWPOLYLINE", "POLYLINE"}:
            if dt == "POLYLINE" and (getattr(ent, "is_poly_face_mesh", False) or getattr(ent, "is_polygon_mesh", False)):
                continue
            if dt == "LWPOLYLINE":
                ext_z = float(ent.dxf.get("extrusion", (0.0, 0.0, 1.0))[2])
                if ext_z < -0.5:
                    wcs_pts = [(float(v.x), float(v.y)) for v in ent.vertices_in_wcs()]
                    raw_bs = [-float(p[2]) for p in ent.get_points("xyb")]
                    verts_xyb = [(px, py, bv) for (px, py), bv in zip(wcs_pts, raw_bs)]
                else:
                    verts_xyb = [(float(p[0]), float(p[1]), float(p[2])) for p in ent.get_points("xyb")]
                is_closed = bool(ent.closed)
            else:
                ocs = ent.ocs()
                ext_z = float(ent.dxf.get("extrusion", (0.0, 0.0, 1.0))[2])
                b_sign = -1.0 if ext_z < -0.5 else 1.0
                verts_xyb = []
                for v in ent.vertices:
                    loc = v.dxf.location
                    wpt = ocs.to_wcs((float(loc.x), float(loc.y), float(loc.z)))
                    b_raw = float(v.dxf.get("bulge", 0.0) or 0.0)
                    verts_xyb.append((float(wpt.x), float(wpt.y), b_sign * b_raw))
                is_closed = bool(ent.is_closed)

            n_v = len(verts_xyb)
            if n_v < 2:
                continue
            seg_count = n_v if (is_closed and n_v >= 3) else (n_v - 1)
            poly_segs: list[tuple[float, float, float, float, float]] = []
            for idx_v in range(seg_count):
                x1, y1, b1 = verts_xyb[idx_v]
                x2, y2, _ = verts_xyb[(idx_v + 1) % n_v]
                if hypot(x2 - x1, y2 - y1) > 1e-6:
                    poly_segs.append((x1, y1, x2, y2, b1))

            for idx_s, (x1, y1, x2, y2, b_val) in enumerate(poly_segs):
                if abs(b_val) <= 1e-6:
                    raw_items.append(
                        _WirePrimitive(
                            kind="line",
                            handle=eh,
                            layer=layer,
                            x1=x1,
                            y1=y1,
                            x2=x2,
                            y2=y2,
                            aabb=(min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)),
                        )
                    )
                    straight_endpoints.append((x1, y1, x2, y2))
                else:
                    clen = hypot(x2 - x1, y2 - y1)
                    ux_c, uy_c = (x2 - x1) / clen, (y2 - y1) / clen
                    aligned_nb = False
                    for nb_i in (idx_s - 1, idx_s + 1):
                        if 0 <= nb_i < len(poly_segs):
                            nx1, ny1, nx2, ny2, nb_b = poly_segs[nb_i]
                            nlen = hypot(nx2 - nx1, ny2 - ny1)
                            if abs(nb_b) <= 1e-6 and nlen > 1e-4:
                                ux_n, uy_n = (nx2 - nx1) / nlen, (ny2 - ny1) / nlen
                                if abs(ux_n * uy_c - uy_n * ux_c) <= 0.35 and (ux_n * ux_c + uy_n * uy_c) >= 0.85:
                                    aligned_nb = True
                                    break
                    raw_items.append(
                        _make_arc_primitive(
                            eh, layer, x1, y1, x2, y2, b_val, has_aligned_neighbor=aligned_nb
                        )
                    )
        elif dt in {"SPLINE", "ELLIPSE"}:
            curve_pts_raw: list[tuple[float, float]] = []
            try:
                curve_pts_raw = [(float(pt.x), float(pt.y)) for pt in ent.flattening(distance=0.1)]
            except Exception:
                if dt == "SPLINE":
                    pts_fb = list(getattr(ent, "fit_points", ())) or list(getattr(ent, "control_points", ()))
                    curve_pts_raw = [(float(pt[0]), float(pt[1])) for pt in pts_fb]
            curve_pts: list[tuple[float, float]] = []
            for pt_xy in curve_pts_raw:
                if not curve_pts or hypot(pt_xy[0] - curve_pts[-1][0], pt_xy[1] - curve_pts[-1][1]) > 1e-6:
                    curve_pts.append(pt_xy)
            is_closed_curve = len(curve_pts) >= 3 and hypot(
                curve_pts[-1][0] - curve_pts[0][0], curve_pts[-1][1] - curve_pts[0][1]
            ) <= 1e-5
            for idx_c in range(len(curve_pts) - 1):
                x1, y1 = curve_pts[idx_c]
                x2, y2 = curve_pts[idx_c + 1]
                prev_pt: tuple[float, float] | None = None
                if idx_c >= 1:
                    prev_pt = curve_pts[idx_c - 1]
                elif is_closed_curve:
                    prev_pt = curve_pts[-2]
                raw_items.append(
                    _WirePrimitive(
                        kind="line",
                        handle=eh,
                        layer=layer,
                        x1=x1,
                        y1=y1,
                        x2=x2,
                        y2=y2,
                        aabb=(min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)),
                        prev_xy=prev_pt,
                    )
                )

    # Also upgrade standalone non-reflex bulged jumper polylines / `ARC`s connected to collinear `LINE` segments
    upgraded: list[_WirePrimitive] = []
    for item in raw_items:
        if (
            item.kind == "arc"
            and not item.is_jumper_bridge
            and radians(40.0) <= item.ccw_sweep_rad <= (pi + 0.10)
            and 0.4 <= hypot(item.x2 - item.x1, item.y2 - item.y1) <= 24.0
            and item.radius <= 15.0
        ):
            clen = hypot(item.x2 - item.x1, item.y2 - item.y1)
            ux_c, uy_c = (item.x2 - item.x1) / clen, (item.y2 - item.y1) / clen
            ext_aligned = False
            for sx1, sy1, sx2, sy2 in straight_endpoints:
                slen = hypot(sx2 - sx1, sy2 - sy1)
                if slen <= 1e-4:
                    continue
                if hypot(sx2 - item.x1, sy2 - item.y1) <= 1e-3:
                    ux_s, uy_s = (sx2 - sx1) / slen, (sy2 - sy1) / slen
                elif hypot(sx1 - item.x1, sy1 - item.y1) <= 1e-3:
                    ux_s, uy_s = (sx1 - sx2) / slen, (sy1 - sy2) / slen
                elif hypot(sx1 - item.x2, sy1 - item.y2) <= 1e-3:
                    ux_s, uy_s = (sx2 - sx1) / slen, (sy2 - sy1) / slen
                elif hypot(sx2 - item.x2, sy2 - item.y2) <= 1e-3:
                    ux_s, uy_s = (sx1 - sx2) / slen, (sy1 - sy2) / slen
                else:
                    continue
                if abs(ux_s * uy_c - uy_s * ux_c) <= 0.35 and (ux_s * ux_c + uy_s * uy_c) >= 0.85:
                    ext_aligned = True
                    break
            if ext_aligned:
                upgraded.append(
                    _WirePrimitive(
                        kind=item.kind,
                        handle=item.handle,
                        layer=item.layer,
                        x1=item.x1,
                        y1=item.y1,
                        x2=item.x2,
                        y2=item.y2,
                        aabb=item.aabb,
                        cx=item.cx,
                        cy=item.cy,
                        radius=item.radius,
                        start_rad=item.start_rad,
                        ccw_sweep_rad=item.ccw_sweep_rad,
                        is_jumper_bridge=True,
                    )
                )
                continue
        upgraded.append(item)
    return upgraded


def _axis_segments(
    msp: Any,
    ignore_layers: frozenset[str],
    *,
    only_layers: frozenset[str] | None = None,
) -> list[tuple[str, str, float, float, float, float]]:
    """Extract 2D conductor/line segments from `LINE`, `ARC`, `LWPOLYLINE`, and 2D `POLYLINE` entities."""
    out: list[tuple[str, str, float, float, float, float]] = []
    for p in _extract_wire_primitives(msp, ignore_layers, only_layers=only_layers):
        if p.kind == "line":
            out.append((p.handle, p.layer, p.x1, p.y1, p.x2, p.y2))
        else:
            n_steps = max(12, int(ceil(p.ccw_sweep_rad / radians(10.0))))
            sx_ccw = p.cx + p.radius * cos(p.start_rad)
            sy_ccw = p.cy + p.radius * sin(p.start_rad)
            ex_ccw = p.cx + p.radius * cos(p.start_rad + p.ccw_sweep_rad)
            ey_ccw = p.cy + p.radius * sin(p.start_rad + p.ccw_sweep_rad)
            sweeps_ccw = hypot(p.x1 - sx_ccw, p.y1 - sy_ccw) <= hypot(p.x1 - ex_ccw, p.y1 - ey_ccw)
            prev_x, prev_y = p.x1, p.y1
            for step_i in range(1, n_steps + 1):
                if step_i == n_steps:
                    nx, ny = p.x2, p.y2
                else:
                    if sweeps_ccw:
                        ang = p.start_rad + (p.ccw_sweep_rad * step_i) / n_steps
                    else:
                        ang = (p.start_rad + p.ccw_sweep_rad) - (p.ccw_sweep_rad * step_i) / n_steps
                    nx, ny = p.cx + p.radius * cos(ang), p.cy + p.radius * sin(ang)
                if hypot(nx - prev_x, ny - prev_y) > 1e-6:
                    out.append((p.handle, p.layer, prev_x, prev_y, nx, ny))
                prev_x, prev_y = nx, ny
    return out


def _segments_strictly_cross(
    ax: float,
    ay: float,
    bx: float,
    by: float,
    cx: float,
    cy: float,
    dx: float,
    dy: float,
    *,
    eps: float = 1e-5,
) -> tuple[float, float] | None:
    dx1, dy1 = bx - ax, by - ay
    dx2, dy2 = dx - cx, dy - cy
    len1 = hypot(dx1, dy1)
    len2 = hypot(dx2, dy2)
    if len1 <= eps or len2 <= eps:
        return None
    denom = dx1 * dy2 - dy1 * dx2
    if abs(denom) <= 1e-7 * len1 * len2:
        return None
    rx, ry = cx - ax, cy - ay
    t = (rx * dy2 - ry * dx2) / denom
    u = (rx * dy1 - ry * dx1) / denom
    t_margin = max(1e-6, eps / len1)
    u_margin = max(1e-6, eps / len2)
    if t_margin < t < 1.0 - t_margin and u_margin < u < 1.0 - u_margin:
        return (ax + t * dx1, ay + t * dy1)
    return None


def _point_strictly_on_arc(px: float, py: float, arc: _WirePrimitive, eps: float) -> bool:
    ang = atan2(py - arc.cy, px - arc.cx) % tau
    rel = _ccw_angle_delta(arc.start_rad, ang)
    ang_margin = max(1e-6, eps / max(arc.radius, 1e-3))
    return ang_margin < rel < (arc.ccw_sweep_rad - ang_margin)


def _line_arc_interior_crossings(line_p: _WirePrimitive, arc_p: _WirePrimitive, eps: float) -> list[tuple[float, float]]:
    if arc_p.is_jumper_bridge:
        # Standard schematic jumper/bridge arc hopping cleanly over `line_p`: its chord crosses `line_p`!
        if _segments_strictly_cross(
            line_p.x1, line_p.y1, line_p.x2, line_p.y2, arc_p.x1, arc_p.y1, arc_p.x2, arc_p.y2, eps=eps
        ) is not None:
            return []

    dx, dy = line_p.x2 - line_p.x1, line_p.y2 - line_p.y1
    seg_len = hypot(dx, dy)
    if seg_len <= eps or arc_p.radius <= eps:
        return []
    fx, fy = line_p.x1 - arc_p.cx, line_p.y1 - arc_p.cy
    qa = dx * dx + dy * dy
    qb = 2.0 * (fx * dx + fy * dy)
    qc = fx * fx + fy * fy - arc_p.radius * arc_p.radius
    disc = qb * qb - 4.0 * qa * qc
    # Tangent touch (`disc <= 0` within tolerance) does not cross through the arc
    if disc <= (2.0 * eps * seg_len) ** 2:
        return []
    sqrt_d = sqrt(disc)
    t_margin = max(1e-6, eps / seg_len)
    pts: list[tuple[float, float]] = []
    for t_root in ((-qb - sqrt_d) / (2.0 * qa), (-qb + sqrt_d) / (2.0 * qa)):
        if t_margin < t_root < 1.0 - t_margin:
            ix = line_p.x1 + t_root * dx
            iy = line_p.y1 + t_root * dy
            if _point_strictly_on_arc(ix, iy, arc_p, eps):
                pts.append((ix, iy))
    return pts


def _arc_arc_interior_crossings(a1: _WirePrimitive, a2: _WirePrimitive, eps: float) -> list[tuple[float, float]]:
    d = hypot(a2.cx - a1.cx, a2.cy - a1.cy)
    if d <= eps or d >= (a1.radius + a2.radius - eps) or d <= (abs(a1.radius - a2.radius) + eps):
        return []
    a_dist = (a1.radius * a1.radius - a2.radius * a2.radius + d * d) / (2.0 * d)
    h_sq = a1.radius * a1.radius - a_dist * a_dist
    if h_sq <= eps * eps:
        return []
    h_perp = sqrt(h_sq)
    ux, uy = (a2.cx - a1.cx) / d, (a2.cy - a1.cy) / d
    mx, my = a1.cx + a_dist * ux, a1.cy + a_dist * uy
    pts: list[tuple[float, float]] = []
    for sign_h in (1.0, -1.0):
        ix = mx - sign_h * h_perp * uy
        iy = my + sign_h * h_perp * ux
        if _point_strictly_on_arc(ix, iy, a1, eps) and _point_strictly_on_arc(ix, iy, a2, eps):
            pts.append((ix, iy))
    if not pts:
        return []
    # Only suppress when a single jumper bridge cleanly hops over a curved wire that actually passes once
    # through the jumper's straight chord gap (never via a chord-vs-chord shortcut!).
    if len(pts) <= 1 and (a1.is_jumper_bridge != a2.is_jumper_bridge):
        jmp_p, wire_p = (a1, a2) if a1.is_jumper_bridge else (a2, a1)
        jmp_chord = _WirePrimitive(
            kind="line",
            handle=jmp_p.handle,
            layer=jmp_p.layer,
            x1=jmp_p.x1,
            y1=jmp_p.y1,
            x2=jmp_p.x2,
            y2=jmp_p.y2,
            aabb=(min(jmp_p.x1, jmp_p.x2), min(jmp_p.y1, jmp_p.y2), max(jmp_p.x1, jmp_p.x2), max(jmp_p.y1, jmp_p.y2)),
        )
        if len(_line_arc_interior_crossings(jmp_chord, wire_p, eps)) == 1:
            return []
    return pts


def _interior_curve_vertex_crossing_on_line(
    curve_seg: _WirePrimitive,
    line_seg: _WirePrimitive,
    eps: float,
) -> tuple[float, float] | None:
    """Detect when `line_seg` crosses transversely right through an internal tessellation vertex `curve_seg.(x1, y1)`."""
    if curve_seg.prev_xy is None or curve_seg.handle == line_seg.handle:
        return None
    lx, ly = line_seg.x2 - line_seg.x1, line_seg.y2 - line_seg.y1
    llen = hypot(lx, ly)
    if llen <= eps:
        return None
    vx, vy = curve_seg.x1, curve_seg.y1
    u = ((vx - line_seg.x1) * lx + (vy - line_seg.y1) * ly) / (llen * llen)
    u_margin = max(1e-6, eps / llen)
    if not (u_margin < u < 1.0 - u_margin):
        return None
    perp_v = ((vx - line_seg.x1) * ly - (vy - line_seg.y1) * lx) / llen
    if abs(perp_v) > eps:
        return None
    px0, py0 = curve_seg.prev_xy
    s_prev = ((px0 - line_seg.x1) * ly - (py0 - line_seg.y1) * lx) / llen
    s_next = ((curve_seg.x2 - line_seg.x1) * ly - (curve_seg.y2 - line_seg.y1) * lx) / llen
    if s_prev * s_next < -(eps * eps):
        return (vx, vy)
    return None


def _find_primitive_crossings(primitives: list[_WirePrimitive]) -> list[tuple[float, float, str, str]]:
    """Find strict interior 2D crossings across straight segments and true `bulge` circular arcs."""
    found: list[tuple[float, float, str, str]] = []
    seen_crossings: set[tuple[float, float, str, str]] = set()
    eps = 1e-5
    n_p = len(primitives)
    if n_p < 2:
        return found

    if n_p >= 64:
        from .netlist import UniformSpatialGrid2D

        prim_grid = UniformSpatialGrid2D(12.0)
        for idx_p, p_item in enumerate(primitives):
            if p_item.kind == "line":
                prim_grid.insert_segment(idx_p, p_item.x1, p_item.y1, p_item.x2, p_item.y2, pad=eps)
            else:
                ax0, ay0, ax1, ay1 = p_item.aabb
                prim_grid.insert_aabb(idx_p, ax0 - eps, ay0 - eps, ax1 + eps, ay1 + eps)

        def _cand_indices(i_cur: int) -> Sequence[int]:
            p_c = primitives[i_cur]
            if p_c.kind == "line" and hypot(p_c.x2 - p_c.x1, p_c.y2 - p_c.y1) > 48.0:
                # Query along DDA cells of long diagonal line rather than its full O(W*H) AABB!
                probe = UniformSpatialGrid2D(prim_grid.cell_size)
                probe.insert_segment(0, p_c.x1, p_c.y1, p_c.x2, p_c.y2, pad=eps)
                c_set: set[int] = set()
                for cell_key in probe._cells:
                    bkt = prim_grid._cells.get(cell_key)
                    if bkt:
                        c_set.update(bkt)
                ax0, ay0, ax1, ay1 = p_c.aabb
                for oid, ox0, oy0, ox1, oy1 in prim_grid._oversized:
                    if not (ox1 < ax0 - eps or ox0 > ax1 + eps or oy1 < ay0 - eps or oy0 > ay1 + eps):
                        c_set.add(oid)
                return sorted(j for j in c_set if j > i_cur)
            ax0, ay0, ax1, ay1 = p_c.aabb
            return sorted(j for j in prim_grid.query_aabb(ax0 - eps, ay0 - eps, ax1 + eps, ay1 + eps) if j > i_cur)
    else:
        def _cand_indices(i_cur: int) -> Sequence[int]:
            return range(i_cur + 1, n_p)

    for i in range(n_p):
        p1 = primitives[i]
        ax0, ay0, ax1, ay1 = p1.aabb
        for j in _cand_indices(i):
            p2 = primitives[j]
            bx0, by0, bx1, by1 = p2.aabb
            if ax1 < bx0 - eps or bx1 < ax0 - eps or ay1 < by0 - eps or by1 < ay0 - eps:
                continue
            if p1.kind == "line" and p2.kind == "line":
                hit = _segments_strictly_cross(p1.x1, p1.y1, p1.x2, p1.y2, p2.x1, p2.y1, p2.x2, p2.y2, eps=eps)
                if hit is None and p1.prev_xy is not None:
                    hit = _interior_curve_vertex_crossing_on_line(p1, p2, eps)
                if hit is None and p2.prev_xy is not None:
                    hit = _interior_curve_vertex_crossing_on_line(p2, p1, eps)
                hits = [hit] if hit is not None else []
            elif p1.kind == "line" and p2.kind == "arc":
                hits = _line_arc_interior_crossings(p1, p2, eps)
            elif p1.kind == "arc" and p2.kind == "line":
                hits = _line_arc_interior_crossings(p2, p1, eps)
            else:
                hits = _arc_arc_interior_crossings(p1, p2, eps)

            for ix, iy in hits:
                px, py = round(ix, 3), round(iy, 3)
                pair_k = (px, py, min(p1.handle, p2.handle), max(p1.handle, p2.handle))
                if pair_k not in seen_crossings:
                    seen_crossings.add(pair_k)
                    found.append((px, py, p1.handle, p2.handle))
    return found


def _find_crossings(
    segments: list[tuple[str, str, float, float, float, float]],
) -> list[tuple[float, float, str, str]]:
    """Find strict interior 2D crossings across `LINE`, `LWPOLYLINE`, and `POLYLINE` segments."""
    prims = [
        _WirePrimitive(
            kind="line",
            handle=h,
            layer=lyr,
            x1=x1,
            y1=y1,
            x2=x2,
            y2=y2,
            aabb=(min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)),
        )
        for h, lyr, x1, y1, x2, y2 in segments
    ]
    return _find_primitive_crossings(prims)


def build_check_markers(
    dxf_path: Path | str,
    journal: dict[str, Any] | None = None,
    *,
    text_checks: dict[str, dict[str, Any]] | None = None,
    crossing_ignore_layers: frozenset[str] = DEFAULT_CROSSING_IGNORE_LAYERS,
    extra_not_checked: list[dict[str, str]] | None = None,
    include_pid_netlist: bool = False,
    diagram_type: str | None = None,
    mode: str | None = None,
    pid_snap_tol_mm: float = 2.0,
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
    cand_prims = _extract_wire_primitives(
        msp,
        crossing_ignore_layers,
        only_layers=None if is_elec_domain else ELECTRICAL_CROSSING_LAYERS,
    )
    unmarked: list[tuple[float, float, str, str]] = []
    if is_elec_domain or cand_prims:
        junctions = [
            (float(e.dxf.center.x), float(e.dxf.center.y))
            for e in msp
            if e.dxftype() == "CIRCLE" and float(e.dxf.radius) <= _JUNCTION_MAX_RADIUS
        ]
        crossings = _find_primitive_crossings(cand_prims)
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

    # 6. Optional curve-native P&ID topological netlist verification
    dtype_norm = str(diagram_type or "").strip().lower()
    mode_norm = str(mode or "").strip().lower()
    run_pid_netlist = bool(
        include_pid_netlist
        or domain_norm in PID_NETLIST_DOMAINS
        or dtype_norm in PID_NETLIST_DOMAINS
        or mode_norm in PID_NETLIST_DOMAINS
    )
    pid_netlist_payload: dict[str, Any] | None = None
    pid_verification_payload: dict[str, Any] | None = None
    pid_not_checked: list[dict[str, str]] = []
    if run_pid_netlist:
        pid_netlist_payload = extract_pid_netlist(doc, snap_tol_mm=pid_snap_tol_mm)
        pid_verification_payload = verify_pid_netlist(pid_netlist_payload, snap_tol_mm=pid_snap_tol_mm)
        for v in pid_verification_payload.get("violations", ()):
            v_handles = list(v.get("handles") or ([v["handle"]] if v.get("handle") else []))
            markers.append(
                {
                    "kind": str(v["code"]).lower(),
                    "code": v["code"],
                    "severity": "error",
                    "message_zh": v["message"],
                    "box": v.get("box") or [v["x"] - 2.0, v["y"] - 2.0, v["x"] + 2.0, v["y"] + 2.0],
                    "point": list(v["xy"]),
                    "xy": list(v["xy"]),
                    "handle": v["handle"],
                    "handles": v_handles,
                    "net_id": v.get("net_id"),
                    "stage_id": stage_of(v_handles),
                }
            )
        if pid_verification_payload.get("status") == "unverified":
            pid_not_checked.append(
                {
                    "item": "P&ID 拓扑网表校核",
                    "reason": (
                        f"未识别到可验证管网（识别到 {pid_netlist_payload['component_count']} 个设备/元件、"
                        f"{pid_netlist_payload['conductor_count']} 条管线、"
                        f"{pid_netlist_payload['net_count']} 个网络），结论标记为 unverified。"
                    ),
                }
            )
        elif pid_verification_payload.get("passed"):
            passed.append(
                {
                    "item": "P&ID 拓扑网表校核",
                    "detail": (
                        f"{pid_netlist_payload['net_count']} 条管网、"
                        f"{pid_netlist_payload['component_count']} 个设备/阀门/仪表拓扑与流向校核 0 错误"
                    ),
                }
            )

    for i, m in enumerate(markers):
        m["id"] = f"m{i + 1:02d}"
        if m.get("stage_id"):
            m["stage_title"] = stage_titles.get(m["stage_id"])

    sev_counts = {"error": 0, "warn": 0, "info": 0}
    for m in markers:
        sev_counts[m["severity"]] = sev_counts.get(m["severity"], 0) + 1
    report: dict[str, Any] = {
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
        "not_checked": [*_DEFAULT_NOT_CHECKED, *pid_not_checked, *(extra_not_checked or [])],
    }
    if run_pid_netlist and pid_netlist_payload is not None and pid_verification_payload is not None:
        report["pid_netlist"] = pid_netlist_payload
        report["pid_verification"] = pid_verification_payload
    return report
