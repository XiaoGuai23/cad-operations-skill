"""WWTP Yard Piping Network Clash Audit, Valve Vault Detail & Coupled Storm-Surge Routing.

Extends steady-state WWTP hydraulic elevation drafting with:
1. Yard piping plan layout (`generate_wwtp_yard_piping_bundle`): treatment tank footprints, gravity/pressure
   yard pipelines, uniform-scale viewport fitting with north arrow, adaptive multi-column manhole schedule
   (`J-01..J-N`), slope checks, and exact 3D segment-to-segment outer-wall & horizontal/vertical clearance
   clash detection (GB 50014);
2. Standard valve vault plan/section detail (`generate_valve_vault_detail_dxf`) with automatic engineering
   scale selection (`1:25`..`1:100`) and collision-free dual-viewport layout across `DN300..DN1600+`;
3. Coupled time-stepping basin routing (`simulate_wwtp_dynamic_storm_routing`) solving dV/dt = Qin(t) - Qout(h, H_tide)
   via L-stable TR-BDF2 with CFL-adaptive sub-stepping, bidirectional Villemonte submerged weir backflow,
   optional outfall/basin flap-gate check valves, and GB 50014 minimum freeboard warnings.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import math
from pathlib import Path
import re
from typing import Any

import ezdxf

from .wwtp_drawings import _resolve_wwtp_datum_and_defaults

_SAFE_WWTP_STEM_RE = re.compile(r"^[A-Za-z0-9._\-\u4e00-\u9fff]+$")
_PRESSURE_PIPE_HINT_RE = re.compile(
    r"(?:压力|加压|有压|提升|强排|给水|自来水|消防|中水|再生水|鼓风|曝气|加药|"
    r"pressure|pressurized|rising[\s_\-]*main|\brising\b|force[\s_\-]*main|\bforce\b|\bpumped\b|\bpotable\b|water[\s_\-]*supply)",
    re.IGNORECASE,
)


def _parse_optional_bool(val: Any, *, field_name: str = "pressure_pipe") -> bool | None:
    """Parse explicit boolean / numeric / string flags without Python `bool('false') == True` pitfalls."""
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        fval = float(val)
        if not math.isfinite(fval):
            raise ValueError(f"non-finite value for {field_name}: {val!r}")
        if fval == 0.0:
            return False
        if fval == 1.0:
            return True
        raise ValueError(f"invalid numeric boolean for {field_name}: {val!r}")
    if isinstance(val, str):
        s = val.strip().lower()
        if not s:
            return None
        if s in {"false", "0", "no", "off", "n", "gravity", "否", "重力", "重力流", "无压"}:
            return False
        if s in {"true", "1", "yes", "on", "y", "pressure", "pressurized", "是", "压力", "压力流", "有压", "加压"}:
            return True
        raise ValueError(f"invalid boolean string for {field_name}: {val!r}")
    return bool(val)


def _infer_pipe_pressure_mode(p: Mapping[str, Any]) -> bool:
    """Resolve whether pipe `p` is pressurized (`pressure_pipe`), honoring explicit boolean/string flags
    first and inferring Chinese/English pressurized pipe naming when `pressure_pipe` is omitted.
    """
    for key in ("pressure_pipe", "is_pressure", "pressurized"):
        if key in p and p[key] is not None:
            parsed = _parse_optional_bool(p[key], field_name=key)
            if parsed is not None:
                return parsed
    flow_mode = str(p.get("flow_mode") or p.get("pipe_type") or p.get("type") or "").strip()
    if flow_mode:
        if re.search(r"(?:重力|无压|gravity)", flow_mode, re.IGNORECASE):
            return False
        if _PRESSURE_PIPE_HINT_RE.search(flow_mode):
            return True
    blob = " ".join(str(p.get(k) or "") for k in ("system", "name", "description"))
    if blob.strip() and _PRESSURE_PIPE_HINT_RE.search(blob):
        return True
    return False


def _classify_pipe_system(system_raw: Any) -> str:
    """Classify a pipe's `system` label into isolated network categories so distinct pipe networks
    (wastewater vs storm vs potable water vs sludge vs air/chemical) NEVER merge into a shared manhole.
    """
    s = str(system_raw or "").strip()
    if not s or s in {"工艺管道", "管道", "pipe", "process"}:
        return "process_default"
    sl = s.lower()
    if re.search(r"(?:给水|自来水|饮用|生活水|消防|洁净水|potable|drinking|water[\s_\-]*supply|domestic[\s_\-]*water|fire[\s_\-]*water)", sl):
        return "water_supply"
    if re.search(r"(?:中水|再生水|回用水|reclaimed)", sl):
        return "reclaimed_water"
    if re.search(r"(?:雨水|排洪|截洪|山洪|storm|rain)", sl):
        return "storm"
    if re.search(r"(?:污泥|排泥|储泥|浓缩|脱水|泥饼|上清液|滤液|sludge|biosolid|supernatant|filtrate)", sl):
        return "sludge"
    if re.search(r"(?:空气|鼓风|曝气|氧气|air|blower|aeration)", sl):
        return "air"
    if re.search(r"(?:沼气|臭气|除臭|biogas|odor)", sl):
        return "biogas"
    if re.search(r"(?:加药|药剂|碳源|次氯酸|pac|pam|chemical|dosing)", sl):
        return "chemical"
    if re.search(r"(?:污水|废水|尾水|进水|出水|混合液|内回流|消化液|超越|合流|sewer|sewage|wastewater|effluent|influent)", sl):
        return "wastewater"
    return f"custom:{sl}"


def _clip_linear_band_1d(
    v0: float,
    v1: float,
    *,
    lo: float | None = None,
    hi: float | None = None,
    t_bounds: tuple[float, float] = (0.0, 1.0),
) -> tuple[float, float] | None:
    """Return closed sub-interval `[t_a, t_b] subseteq t_bounds` where `lo <= v0 + t*(v1 - v0) <= hi`."""
    ta, tb = t_bounds
    if tb < ta - 1e-12:
        return None
    dv = v1 - v0
    if hi is not None:
        if abs(dv) <= 1e-12:
            if v0 > hi + 1e-9:
                return None
        else:
            t_r = (hi - v0) / dv
            if dv > 0.0:
                tb = min(tb, t_r)
            else:
                ta = max(ta, t_r)
    if lo is not None:
        if abs(dv) <= 1e-12:
            if v0 < lo - 1e-9:
                return None
        else:
            t_r = (lo - v0) / dv
            if dv > 0.0:
                ta = max(ta, t_r)
            else:
                tb = min(tb, t_r)
    if tb < ta - 1e-10:
        return None
    return ta, max(ta, tb)


def _validate_safe_wwtp_stem(stem: str) -> str:
    cleaned = str(stem or "").strip()
    if (
        not cleaned
        or cleaned in {".", ".."}
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or not _SAFE_WWTP_STEM_RE.match(cleaned)
    ):
        raise ValueError(f"invalid WWTP output stem: {stem!r}")
    return cleaned


DEFAULT_YARD_TANKS: tuple[dict[str, Any], ...] = (
    {"id": "T01", "name": "粗格栅及提升泵房", "x_m": 18.0, "y_m": 62.0, "w_m": 18.0, "h_m": 12.0},
    {"id": "T02", "name": "细格栅及旋流沉砂池", "x_m": 52.0, "y_m": 62.0, "w_m": 20.0, "h_m": 12.0},
    {"id": "T03", "name": "AAO生物反应池", "x_m": 92.0, "y_m": 54.0, "w_m": 44.0, "h_m": 28.0},
    {"id": "T04", "name": "二沉池", "x_m": 156.0, "y_m": 56.0, "w_m": 28.0, "h_m": 26.0},
    {"id": "T05", "name": "高效沉淀及紫外消毒池", "x_m": 202.0, "y_m": 62.0, "w_m": 24.0, "h_m": 14.0},
    {"id": "S01", "name": "污泥浓缩脱水机房", "x_m": 132.0, "y_m": 16.0, "w_m": 26.0, "h_m": 14.0},
)

DEFAULT_YARD_PIPES: tuple[dict[str, Any], ...] = (
    {"id": "P-WW-01", "system": "污水主干管", "dn_mm": 800, "x1_m": 36.0, "y1_m": 68.0, "z1_invert_m": -1.20, "x2_m": 52.0, "y2_m": 68.0, "z2_invert_m": -1.28},
    {"id": "P-WW-02", "system": "污水主干管", "dn_mm": 800, "x1_m": 72.0, "y1_m": 68.0, "z1_invert_m": -1.35, "x2_m": 92.0, "y2_m": 68.0, "z2_invert_m": -1.45},
    {"id": "P-WW-03", "system": "污水主干管", "dn_mm": 900, "x1_m": 136.0, "y1_m": 68.0, "z1_invert_m": -1.65, "x2_m": 156.0, "y2_m": 68.0, "z2_invert_m": -1.75},
    {"id": "P-WW-04", "system": "尾水排放管", "dn_mm": 900, "x1_m": 184.0, "y1_m": 68.0, "z1_invert_m": -1.90, "x2_m": 202.0, "y2_m": 68.0, "z2_invert_m": -2.00},
    # Crossing sludge return line routed safely deeper below P-WW-03
    {"id": "P-SL-01", "system": "剩余及回流污泥管", "dn_mm": 400, "x1_m": 146.0, "y1_m": 82.0, "z1_invert_m": -2.55, "x2_m": 146.0, "y2_m": 30.0, "z2_invert_m": -2.85},
)

_STD_SITE_SCALES: tuple[int, ...] = (
    50,
    100,
    150,
    200,
    250,
    300,
    400,
    500,
    600,
    750,
    800,
    1000,
    1250,
    1500,
    2000,
    2500,
    3000,
    4000,
    5000,
    7500,
    10000,
)

_STD_DETAIL_SCALES: tuple[int, ...] = (20, 25, 30, 40, 50, 60, 75, 100)


def _segment_intersection_2d(
    ax1: float, ay1: float, ax2: float, ay2: float,
    bx1: float, by1: float, bx2: float, by2: float,
) -> tuple[float, float, float, float] | None:
    """Return (ix, iy, t_a, t_b) if proper interior/endpoint intersection exists."""
    dax, day = ax2 - ax1, ay2 - ay1
    dbx, dby = bx2 - bx1, by2 - by1
    denom = dax * dby - day * dbx
    if abs(denom) < 1e-9:
        return None
    dx, dy = bx1 - ax1, by1 - ay1
    ta = (dx * dby - dy * dbx) / denom
    tb = (dx * day - dy * dax) / denom
    if -1e-6 <= ta <= 1.0 + 1e-6 and -1e-6 <= tb <= 1.0 + 1e-6:
        ix = ax1 + ta * dax
        iy = ay1 + ta * day
        return ix, iy, max(0.0, min(1.0, ta)), max(0.0, min(1.0, tb))
    return None


def _segment_collinear_overlap_2d(
    ax1: float, ay1: float, ax2: float, ay2: float,
    bx1: float, by1: float, bx2: float, by2: float,
) -> dict[str, Any] | None:
    """Detect collinear or closely parallel 2D pipe segments with positive longitudinal overlap (`> 0.05 m`)."""
    dax, day = ax2 - ax1, ay2 - ay1
    dbx, dby = bx2 - bx1, by2 - by1
    la = math.hypot(dax, day)
    lb = math.hypot(dbx, dby)
    if la < 1e-6 or lb < 1e-6:
        return None
    sin_theta = abs(dax * dby - day * dbx) / (la * lb)
    if sin_theta > 1e-3:
        return None
    ux, uy = dax / la, day / la
    sb1 = (bx1 - ax1) * ux + (by1 - ay1) * uy
    sb2 = (bx2 - ax1) * ux + (by2 - ay1) * uy
    if abs(sb2 - sb1) < 1e-6:
        return None
    ov_start = max(0.0, min(sb1, sb2))
    ov_end = min(la, max(sb1, sb2))
    ov_len = ov_end - ov_start
    if ov_len <= 0.05:
        return None
    ta_s = max(0.0, min(1.0, ov_start / la))
    ta_e = max(0.0, min(1.0, ov_end / la))
    tb_s = max(0.0, min(1.0, (ov_start - sb1) / (sb2 - sb1)))
    tb_e = max(0.0, min(1.0, (ov_end - sb1) / (sb2 - sb1)))
    bxs = bx1 + tb_s * dbx
    bys = by1 + tb_s * dby
    bxe = bx1 + tb_e * dbx
    bye = by1 + tb_e * dby
    sp_s = -(bxs - ax1) * uy + (bys - ay1) * ux
    sp_e = -(bxe - ax1) * uy + (bye - ay1) * ux
    if sp_s * sp_e <= 0.0:
        min_perp = 0.0
        denom_sp = abs(sp_s - sp_e)
        u_crit = (abs(sp_s) / denom_sp) if denom_sp > 1e-12 else 0.5
    elif abs(sp_s) <= abs(sp_e):
        min_perp = abs(sp_s)
        u_crit = 0.0
    else:
        min_perp = abs(sp_e)
        u_crit = 1.0
    s_crit = ov_start + u_crit * (ov_end - ov_start)
    return {
        "overlap_length_m": ov_len,
        "perp_dist_m": min_perp,
        "max_perp_dist_m": max(abs(sp_s), abs(sp_e)),
        "signed_perp_start_m": sp_s,
        "signed_perp_end_m": sp_e,
        "crosses_centerline": bool(sp_s * sp_e <= 0.0),
        "mid_x_m": ax1 + s_crit * ux,
        "mid_y_m": ay1 + s_crit * uy,
        "ta_start": ta_s,
        "ta_end": ta_e,
        "tb_start": tb_s,
        "tb_end": tb_e,
    }


def _closest_points_segments_nd(
    a0: Sequence[float],
    a1: Sequence[float],
    b0: Sequence[float],
    b1: Sequence[float],
) -> tuple[float, float, float]:
    """Exact minimum Euclidean distance and parameters `(s, t) in [0, 1]^2` between two segments in R^k."""
    dim = len(a0)
    u = [a1[m] - a0[m] for m in range(dim)]
    v = [b1[m] - b0[m] for m in range(dim)]
    w0 = [a0[m] - b0[m] for m in range(dim)]

    a = sum(u[m] * u[m] for m in range(dim))
    b = sum(u[m] * v[m] for m in range(dim))
    c = sum(v[m] * v[m] for m in range(dim))
    d = sum(u[m] * w0[m] for m in range(dim))
    e = sum(v[m] * w0[m] for m in range(dim))

    cands: list[tuple[float, float]] = []
    denom = a * c - b * b
    scale_ac = max(1.0, a * c)
    if denom > 1e-12 * scale_ac:
        s_star = (b * e - c * d) / denom
        t_star = (a * e - b * d) / denom
        if 0.0 <= s_star <= 1.0 and 0.0 <= t_star <= 1.0:
            cands.append((s_star, t_star))

    cands.append((0.0, max(0.0, min(1.0, e / c)) if c > 1e-12 else 0.0))
    cands.append((1.0, max(0.0, min(1.0, (e + b) / c)) if c > 1e-12 else 0.0))
    cands.append((max(0.0, min(1.0, -d / a)) if a > 1e-12 else 0.0, 0.0))
    cands.append((max(0.0, min(1.0, (b - d) / a)) if a > 1e-12 else 0.0, 1.0))

    if denom <= 1e-9 * scale_ac and a > 1e-12 and c > 1e-12:
        sig0 = -d / a
        sig1 = (b - d) / a
        lo = max(0.0, min(sig0, sig1))
        hi = min(1.0, max(sig0, sig1))
        if hi >= lo:
            s_mid = 0.5 * (lo + hi)
            t_mid = max(0.0, min(1.0, (e + b * s_mid) / c))
            cands.append((s_mid, t_mid))

    best_s, best_t = 0.0, 0.0
    best_d2 = float("inf")
    for s_val, t_val in cands:
        d2 = sum((w0[m] + s_val * u[m] - t_val * v[m]) ** 2 for m in range(dim))
        if d2 < best_d2:
            best_d2 = d2
            best_s, best_t = s_val, t_val
    return best_s, best_t, math.sqrt(max(0.0, best_d2))


def _segment_rect_clip_2d(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    rx0: float,
    ry0: float,
    rx1: float,
    ry1: float,
) -> tuple[float, float] | None:
    """Clip 2D segment `(x1,y1)->(x2,y2)` (`t in [0,1]`) against axis-aligned rectangle `[rx0,rx1]x[ry0,ry1]`."""
    if rx1 < rx0 or ry1 < ry0:
        return None
    dx = x2 - x1
    dy = y2 - y1
    t_enter = 0.0
    t_exit = 1.0
    for p_dir, q_dist in (
        (-dx, x1 - rx0),
        (dx, rx1 - x1),
        (-dy, y1 - ry0),
        (dy, ry1 - y1),
    ):
        if abs(p_dir) <= 1e-12:
            if q_dist < -1e-9:
                return None
        else:
            t_val = q_dist / p_dir
            if p_dir < 0.0:
                if t_val > t_exit:
                    return None
                if t_val > t_enter:
                    t_enter = t_val
            else:
                if t_val < t_enter:
                    return None
                if t_val < t_exit:
                    t_exit = t_val
    if t_exit < t_enter - 1e-9:
        return None
    return max(0.0, t_enter), min(1.0, t_exit)


def _active_pipe_intervals(
    pa: Mapping[str, Any],
    pb: Mapping[str, Any],
    *,
    min_horizontal_clearance_m: float,
    trench_collar: bool = False,
) -> tuple[float, float, float, float] | None:
    """Return active parameter intervals `(ta0, ta1, tb0, tb1)` after trimming only manhole wall collars.

    - `trench_collar=False`: trims only the tight concrete manhole chamber wall (`<= 0.85 m`) at genuine
      shared-manhole junctions so mid-pipe crossings and 3D outer-wall intrusions are always detected;
    - `trench_collar=True`: trims wide-angle (`>= 25 deg`) manhole benching collars when checking parallel
      trench soil separation (`min_horizontal_clearance_m`).
    """
    la = math.hypot(pa["x2_m"] - pa["x1_m"], pa["y2_m"] - pa["y1_m"])
    lb = math.hypot(pb["x2_m"] - pb["x1_m"], pb["y2_m"] - pb["y1_m"])
    if la < 1e-6 or lb < 1e-6:
        return 0.0, 1.0, 0.0, 1.0

    pa_press = bool(pa.get("pressure_pipe", False))
    pb_press = bool(pb.get("pressure_pipe", False))
    # Pressurized force mains and distinct pipe networks NEVER share open gravity manhole chambers!
    if pa_press != pb_press or pa.get("system_group") != pb.get("system_group"):
        return 0.0, 1.0, 0.0, 1.0

    # Never trim away a genuine barrel-through-barrel interior crossing even if endpoints sit <= 0.25 m apart!
    raw_hit = _segment_intersection_2d(
        pa["x1_m"], pa["y1_m"], pa["x2_m"], pa["y2_m"],
        pb["x1_m"], pb["y1_m"], pb["x2_m"], pb["y2_m"],
    )
    if raw_hit is not None:
        _, _, ta_r, tb_r = raw_hit
        if (
            ta_r * la > 0.02
            and (1.0 - ta_r) * la > 0.02
            and tb_r * lb > 0.02
            and (1.0 - tb_r) * lb > 0.02
        ):
            return 0.0, 1.0, 0.0, 1.0

    both_shared = (
        pa["start_mh"] is not None
        and pa["end_mh"] is not None
        and (
            (pa["start_mh"] == pb["start_mh"] and pa["end_mh"] == pb["end_mh"])
            or (pa["start_mh"] == pb["end_mh"] and pa["end_mh"] == pb["start_mh"])
        )
    )
    if both_shared:
        return 0.0, 1.0, 0.0, 1.0

    ta0, ta1 = 0.0, 1.0
    tb0, tb1 = 0.0, 1.0
    r_sum = 0.5 * (pa["outer_d_m"] + pb["outer_d_m"])

    for ea in (0, 1):
        mha = pa["start_mh"] if ea == 0 else pa["end_mh"]
        if mha is None:
            continue
        pax = pa["x1_m"] if ea == 0 else pa["x2_m"]
        pay = pa["y1_m"] if ea == 0 else pa["y2_m"]
        vax = (pa["x2_m"] - pa["x1_m"]) / la if ea == 0 else (pa["x1_m"] - pa["x2_m"]) / la
        vay = (pa["y2_m"] - pa["y1_m"]) / la if ea == 0 else (pa["y1_m"] - pa["y2_m"]) / la

        for eb in (0, 1):
            mhb = pb["start_mh"] if eb == 0 else pb["end_mh"]
            if mha != mhb:
                continue
            pbx = pb["x1_m"] if eb == 0 else pb["x2_m"]
            pby = pb["y1_m"] if eb == 0 else pb["y2_m"]
            ep_dist = math.hypot(pax - pbx, pay - pby)
            if pa_press and pb_press and ep_dist > 0.02:
                continue
            vbx = (pb["x2_m"] - pb["x1_m"]) / lb if eb == 0 else (pb["x1_m"] - pb["x2_m"]) / lb
            vby = (pb["y2_m"] - pb["y1_m"]) / lb if eb == 0 else (pb["y1_m"] - pb["y2_m"]) / lb
            cos_ang = max(-1.0, min(1.0, vax * vbx + vay * vby))
            ang_rad = math.acos(cos_ang)

            if ang_rad >= math.radians(25.0):
                denom_sin = max(0.42, 2.0 * math.sin(0.5 * ang_rad))
                if trench_collar:
                    trim_m = min(
                        2.2,
                        0.32 * min(la, lb),
                        max(1.0, (r_sum + min_horizontal_clearance_m + ep_dist + 0.05) / denom_sin),
                    )
                else:
                    trim_m = min(
                        1.45,
                        0.20 * min(la, lb),
                        max(0.75, (r_sum + 0.20 + ep_dist) / max(0.50, denom_sin)),
                    )
            elif ep_dist <= 0.05:
                # Exact single-vertex wye bifurcation at acute angle: trim only inner manhole wall
                trim_m = min(0.80, 0.12 * min(la, lb))
            else:
                # Separate pipe portals within <= 0.25 m: zero trim so any mid-run crossing/clash is caught!
                trim_m = 0.0

            if trim_m > 0.0:
                if ea == 0:
                    ta0 = max(ta0, trim_m / la)
                else:
                    ta1 = min(ta1, 1.0 - trim_m / la)
                if eb == 0:
                    tb0 = max(tb0, trim_m / lb)
                else:
                    tb1 = min(tb1, 1.0 - trim_m / lb)

    if ta1 <= ta0 + 1e-5 or tb1 <= tb0 + 1e-5:
        return None
    return ta0, ta1, tb0, tb1


def _pipe_point_3d(p: Mapping[str, Any], t: float) -> tuple[float, float, float, float, float]:
    """Return `(x, y, z_center, z_outer_bot, z_outer_top)` at normalized parameter `t in [0, 1]`.

    `z1_invert_m` / `z2_invert_m` denote the inner bottom (invert / 管内底标高) of the pipe:
    - `z_center = z_invert + 0.5 * dn_m`
    - `z_outer_bot = z_invert - wall_t_m`
    - `z_outer_top = z_invert + dn_m + wall_t_m`
    """
    x = p["x1_m"] + t * (p["x2_m"] - p["x1_m"])
    y = p["y1_m"] + t * (p["y2_m"] - p["y1_m"])
    z_inv = p["z1_invert_m"] + t * (p["z2_invert_m"] - p["z1_invert_m"])
    dn_m = float(p.get("dn_m", float(p.get("dn_mm", 500.0)) / 1000.0))
    od = float(p["outer_d_m"])
    wall_t_m = float(p.get("wall_t_m", max(0.0, 0.5 * (od - dn_m))))
    z_center = z_inv + 0.5 * dn_m
    return x, y, z_center, z_inv - wall_t_m, z_inv + dn_m + wall_t_m


def _segment_circle_clip_2d(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    cx: float,
    cy: float,
    radius: float,
) -> tuple[float, float] | None:
    """Clip 2D segment `(x1,y1)->(x2,y2)` (`t in [0,1]`) against closed disk `|(x,y)-(cx,cy)| <= radius`."""
    if radius <= 0.0:
        return None
    dx = x2 - x1
    dy = y2 - y1
    fx = x1 - cx
    fy = y1 - cy
    a = dx * dx + dy * dy
    c = fx * fx + fy * fy - radius * radius
    if a <= 1e-12:
        return (0.0, 1.0) if c <= 0.0 else None
    b = 2.0 * (fx * dx + fy * dy)
    disc = b * b - 4.0 * a * c
    if disc < 0.0:
        return None
    sq = math.sqrt(max(0.0, disc))
    t0 = (-b - sq) / (2.0 * a)
    t1 = (-b + sq) / (2.0 * a)
    if t1 < 0.0 or t0 > 1.0:
        return None
    lo = max(0.0, t0)
    hi = min(1.0, t1)
    if hi < lo - 1e-9:
        return None
    return lo, max(lo, hi)


def _parse_tank_spec(tk: Mapping[str, Any], t_idx: int) -> dict[str, Any] | None:
    """Normalize a rectangular (`w_m`, `h_m`) or circular (`diameter_m` / `r_m` / `radius_m`) tank footprint."""
    tk_id = str(tk.get("id", f"T-{t_idx + 1:02d}"))
    tk_name = str(tk.get("name", tk_id))
    has_circle = (
        any(k in tk and tk[k] is not None for k in ("diameter_m", "r_m", "radius_m"))
        or str(tk.get("shape", "")).strip().lower() in {"circle", "circular", "round"}
    )

    z_bot = -float("inf")
    for bk in ("bottom_level_m", "z_bottom_m", "floor_elevation_m", "invert_m", "slab_bottom_m"):
        if bk in tk and tk[bk] is not None:
            z_bot = float(tk[bk]) - float(tk.get("slab_thickness_m", 0.0))
            break

    z_top = float("inf")
    for tk_key in ("top_wall_m", "z_top_m", "top_level_m", "wall_top_m"):
        if tk_key in tk and tk[tk_key] is not None:
            z_top = float(tk[tk_key])
            break
    else:
        if "water_level_m" in tk and tk["water_level_m"] is not None:
            z_top = float(tk["water_level_m"]) + float(tk.get("freeboard_m", 0.50))

    if has_circle:
        if "diameter_m" in tk and tk["diameter_m"] is not None:
            r_m = 0.5 * float(tk["diameter_m"])
        elif "r_m" in tk and tk["r_m"] is not None:
            r_m = float(tk["r_m"])
        else:
            r_m = float(tk.get("radius_m", 0.0))
        if not math.isfinite(r_m) or r_m <= 0.0:
            return None
        cx = float(tk["cx_m"]) if "cx_m" in tk and tk["cx_m"] is not None else float(tk["x_m"])
        cy = float(tk["cy_m"]) if "cy_m" in tk and tk["cy_m"] is not None else float(tk["y_m"])
        return {
            "id": tk_id,
            "name": tk_name,
            "shape": "circular",
            "cx_m": cx,
            "cy_m": cy,
            "r_m": r_m,
            "bbox": (cx - r_m, cy - r_m, cx + r_m, cy + r_m),
            "z_bot_m": z_bot,
            "z_top_m": z_top,
        }

    tx0, ty0 = float(tk["x_m"]), float(tk["y_m"])
    tw, th = float(tk["w_m"]), float(tk["h_m"])
    if not (math.isfinite(tw) and math.isfinite(th)) or tw <= 0.0 or th <= 0.0:
        return None
    return {
        "id": tk_id,
        "name": tk_name,
        "shape": "rectangular",
        "x_m": tx0,
        "y_m": ty0,
        "w_m": tw,
        "h_m": th,
        "bbox": (tx0, ty0, tx0 + tw, ty0 + th),
        "z_bot_m": z_bot,
        "z_top_m": z_top,
    }


def audit_yard_piping_clashes(
    pipes: Sequence[Mapping[str, Any]],
    *,
    tanks: Sequence[Mapping[str, Any]] | None = None,
    min_vertical_clearance_m: float = 0.15,
    min_horizontal_clearance_m: float = 0.50,
    min_gravity_slope_permille: float = 1.0,
) -> dict[str, Any]:
    """Check 2D plan crossings, collinear overlaps, 3D skew proximity, and tank footprint intrusions (GB 50014)."""
    issues: list[dict[str, Any]] = []
    crossings: list[dict[str, Any]] = []
    tank_clashes: list[dict[str, Any]] = []
    manholes: list[dict[str, Any]] = []
    seen_mh: list[tuple[float, float, bool, str]] = []

    def _register_mh(
        xm: float,
        ym: float,
        z_inv: float,
        *,
        pressure_pipe: bool = False,
        system_group: str = "process_default",
    ) -> str:
        # Pressurized pipes have no open gravity manhole chambers, and distinct pipe networks
        # (wastewater vs storm vs potable water vs sludge) NEVER merge into one manhole!
        merge_tol = 0.02 if pressure_pipe else 0.25
        for idx, (mx, my, is_press_mh, sys_mh) in enumerate(seen_mh):
            if is_press_mh != pressure_pipe or sys_mh != system_group:
                continue
            if math.hypot(xm - mx, ym - my) <= merge_tol:
                manholes[idx]["min_invert_m"] = round(min(manholes[idx]["min_invert_m"], z_inv), 3)
                return manholes[idx]["id"]
        mid = f"J-{len(manholes) + 1:02d}"
        seen_mh.append((xm, ym, pressure_pipe, system_group))
        manholes.append(
            {
                "id": mid,
                "x_m": round(xm, 2),
                "y_m": round(ym, 2),
                "min_invert_m": round(z_inv, 3),
                "node_kind": "pressure_node" if pressure_pipe else "gravity_manhole",
                "system_group": system_group,
            }
        )
        return mid

    def _check_potable_below_sewer(
        p1: Mapping[str, Any],
        p2: Mapping[str, Any],
        *,
        z1_bot: float,
        z1_top: float,
        z2_bot: float,
        z2_top: float,
        xm: float,
        ym: float,
        clear_v_val: float,
        kind_lbl: str = "crossing",
    ) -> dict[str, Any] | None:
        g1 = p1.get("system_group", "")
        g2 = p2.get("system_group", "")
        foul_groups = {"wastewater", "sludge"}
        if g1 == "water_supply" and g2 in foul_groups:
            p_wat, z_wat_bot = p1, z1_bot
            p_foul, z_foul_top = p2, z2_top
        elif g2 == "water_supply" and g1 in foul_groups:
            p_wat, z_wat_bot = p2, z2_bot
            p_foul, z_foul_top = p1, z1_top
        else:
            return None
        if bool(p_wat.get("steel_casing") or p_foul.get("steel_casing")):
            return None
        if z_wat_bot < z_foul_top - 1e-6:
            return {
                "code": "POTABLE_BELOW_SEWER_GB50289",
                "kind": kind_lbl,
                "pipes": [p1["id"], p2["id"]],
                "water_pipe_id": p_wat["id"],
                "sewer_pipe_id": p_foul["id"],
                "x_m": round(xm, 2),
                "y_m": round(ym, 2),
                "water_outer_bot_m": round(z_wat_bot, 3),
                "sewer_outer_top_m": round(z_foul_top, 3),
                "vertical_clear_m": round(clear_v_val, 3),
                "message_zh": (
                    f"违反 GB 50289 / GB 50014：给水管 {p_wat['id']} 位于污水/污泥管 {p_foul['id']} 下方交叉布置"
                    f"（给水管外壁底 {z_wat_bot:+.3f}m < 污水管外壁顶 {z_foul_top:+.3f}m），存在渗漏污染风险！"
                ),
            }
        return None

    norm_pipes: list[dict[str, Any]] = []
    for idx, p in enumerate(pipes):
        pid = str(p.get("id", f"P-{idx + 1:02d}"))
        dn_mm = float(p.get("dn_mm", 500.0))
        x1, y1, z1 = float(p["x1_m"]), float(p["y1_m"]), float(p["z1_invert_m"])
        x2, y2, z2 = float(p["x2_m"]), float(p["y2_m"]), float(p["z2_invert_m"])
        if not all(math.isfinite(v) for v in (dn_mm, x1, y1, z1, x2, y2, z2)):
            raise ValueError(f"pipe {pid!r} contains non-finite coordinates or dn_mm")
        if dn_mm <= 0.0:
            issues.append(
                {
                    "code": "INVALID_PIPE_DIAMETER",
                    "pipe_id": pid,
                    "dn_mm": dn_mm,
                    "message_zh": f"管段 {pid} 公称直径无效 (DN={dn_mm:g} mm <= 0)！",
                }
            )
            dn_m = max(0.01, abs(dn_mm) / 1000.0)
        else:
            dn_m = dn_mm / 1000.0
        wall_t_m = max(0.012, 0.08 * dn_m)
        outer_d_m = dn_m + 2.0 * wall_t_m
        horiz_len = math.hypot(x2 - x1, y2 - y1)
        is_vertical = horiz_len < 1e-6
        drop_m = z1 - z2
        vert_len = abs(drop_m)
        is_zero_length = is_vertical and vert_len <= 1e-6
        system_str = str(p.get("system", "工艺管道"))
        system_group = _classify_pipe_system(system_str)
        pressure_pipe = _infer_pipe_pressure_mode(p)
        slope_permille = 0.0 if is_vertical else ((drop_m / horiz_len) * 1000.0)
        if is_vertical:
            mh_start = _register_mh(x1, y1, z1, pressure_pipe=pressure_pipe, system_group=system_group)
            _register_mh(x1, y1, z2, pressure_pipe=pressure_pipe, system_group=system_group)
            mh_end = mh_start
        else:
            mh_start = _register_mh(x1, y1, z1, pressure_pipe=pressure_pipe, system_group=system_group)
            mh_end = _register_mh(x2, y2, z2, pressure_pipe=pressure_pipe, system_group=system_group)
        if not pressure_pipe:
            if is_vertical:
                if drop_m < -1e-6:
                    issues.append(
                        {
                            "code": "REVERSE_GRAVITY_RISER",
                            "category": "PIPE_SLOPE_INSUFFICIENT",
                            "pipe_id": pid,
                            "drop_m": round(drop_m, 3),
                            "z1_invert_m": round(z1, 3),
                            "z2_invert_m": round(z2, 3),
                            "slope_permille": 0.0,
                            "required_permille": round(min_gravity_slope_permille, 3),
                        }
                    )
                elif abs(drop_m) <= 1e-6:
                    issues.append(
                        {
                            "code": "PIPE_SLOPE_INSUFFICIENT",
                            "pipe_id": pid,
                            "drop_m": round(drop_m, 3),
                            "z1_invert_m": round(z1, 3),
                            "z2_invert_m": round(z2, 3),
                            "slope_permille": 0.0,
                            "required_permille": round(min_gravity_slope_permille, 3),
                        }
                    )
            elif slope_permille < min_gravity_slope_permille - 1e-6:
                issues.append(
                    {
                        "code": "PIPE_SLOPE_INSUFFICIENT",
                        "pipe_id": pid,
                        "drop_m": round(drop_m, 3),
                        "z1_invert_m": round(z1, 3),
                        "z2_invert_m": round(z2, 3),
                        "slope_permille": round(slope_permille, 3),
                        "required_permille": round(min_gravity_slope_permille, 3),
                        "reverse_flow": bool(drop_m < -1e-6),
                    }
                )
        if is_zero_length:
            issues.append(
                {
                    "code": "ZERO_LENGTH_PIPE",
                    "pipe_id": pid,
                    "x_m": round(x1, 2),
                    "y_m": round(y1, 2),
                    "z_invert_m": round(z1, 3),
                    "message_zh": f"管段 {pid} 起止三维坐标完全重合（零长度退化管段）！",
                }
            )
        norm_pipes.append(
            {
                "id": pid,
                "system": system_str,
                "system_group": system_group,
                "steel_casing": bool(_parse_optional_bool(p.get("steel_casing"), field_name="steel_casing")),
                "dn_mm": dn_mm,
                "dn_m": dn_m,
                "wall_t_m": wall_t_m,
                "outer_d_m": outer_d_m,
                "x1_m": x1,
                "y1_m": y1,
                "z1_invert_m": z1,
                "x2_m": x2,
                "y2_m": y2,
                "z2_invert_m": z2,
                "drop_m": round(drop_m, 3),
                "pressure_pipe": pressure_pipe,
                "length_m": round(horiz_len, 2),
                "vertical_length_m": round(vert_len, 3),
                "is_vertical": is_vertical,
                "slope_permille": round(slope_permille, 2),
                "start_mh": mh_start,
                "end_mh": mh_end,
            }
        )

    for i in range(len(norm_pipes)):
        for j in range(i + 1, len(norm_pipes)):
            pa, pb = norm_pipes[i], norm_pipes[j]
            od_sum_half = 0.5 * (pa["outer_d_m"] + pb["outer_d_m"])

            # 0. Vertical riser(s): treat vertical pipe as a flat-ended finite cylinder spanning [min(z1,z2), max(z1,z2)]
            #    (NEVER inflate top/bottom by a +0.5*od hemispherical capsule cap!)
            if pa["is_vertical"] or pb["is_vertical"]:
                if pa["is_vertical"] and pb["is_vertical"]:
                    dh_vv = math.hypot(pa["x1_m"] - pb["x1_m"], pa["y1_m"] - pb["y1_m"])
                    hc_vv = dh_vv - od_sum_half
                    zva0, zva1 = min(pa["z1_invert_m"], pa["z2_invert_m"]), max(pa["z1_invert_m"], pa["z2_invert_m"])
                    zvb0, zvb1 = min(pb["z1_invert_m"], pb["z2_invert_m"]), max(pb["z1_invert_m"], pb["z2_invert_m"])
                    vc_vv = max(zva0 - zvb1, zvb0 - zva1)
                    if vc_vv >= min_vertical_clearance_m - 1e-6 or hc_vv >= min_horizontal_clearance_m - 1e-6:
                        continue
                    w3_vv = max(hc_vv, vc_vv) if (hc_vv <= 0.0 and vc_vv <= 0.0) else math.hypot(max(0.0, hc_vv), max(0.0, vc_vv))
                    v_code = "PIPE_3D_CLASH" if w3_vv <= 0.0 else ("PIPE_VERTICAL_CLEARANCE_LOW" if hc_vv <= 0.0 else "PIPE_HORIZONTAL_CLEARANCE_LOW")
                    rec_vv = {
                        "kind": "vertical_riser_proximity",
                        "pipes": [pa["id"], pb["id"]],
                        "x_m": round(0.5 * (pa["x1_m"] + pb["x1_m"]), 2),
                        "y_m": round(0.5 * (pa["y1_m"] + pb["y1_m"]), 2),
                        "horizontal_clear_m": round(hc_vv, 3),
                        "vertical_clear_m": round(vc_vv, 3),
                        "outer_wall_clear_m": round(w3_vv, 3),
                        "required_clear_m": round(min_vertical_clearance_m if hc_vv <= 0.0 else min_horizontal_clearance_m, 3),
                        "ok": False,
                    }
                    crossings.append(rec_vv)
                    issues.append({"code": v_code, **{k: v for k, v in rec_vv.items() if k != "ok"}})
                    continue

                pv, ph = (pa, pb) if pa["is_vertical"] else (pb, pa)
                xv, yv = pv["x1_m"], pv["y1_m"]
                zv_bot = min(pv["z1_invert_m"], pv["z2_invert_m"])
                zv_top = max(pv["z1_invert_m"], pv["z2_invert_m"])
                lh = math.hypot(ph["x2_m"] - ph["x1_m"], ph["y2_m"] - ph["y1_m"])
                th0, th1 = 0.0, 1.0
                same_press_mode = (
                    bool(ph.get("pressure_pipe", False)) == bool(pv.get("pressure_pipe", False))
                    and ph.get("system_group") == pv.get("system_group")
                )
                trim_v = min(1.2, 0.28 * lh, max(0.85, od_sum_half + min_horizontal_clearance_m + 0.05))
                if same_press_mode and ph["start_mh"] is not None and ph["start_mh"] == pv["start_mh"] and (zv_bot - 0.50 <= ph["z1_invert_m"] <= zv_top + 0.50):
                    th0 = max(th0, trim_v / lh)
                if same_press_mode and ph["end_mh"] is not None and ph["end_mh"] == pv["start_mh"] and (zv_bot - 0.50 <= ph["z2_invert_m"] <= zv_top + 0.50):
                    th1 = min(th1, 1.0 - trim_v / lh)
                if th1 <= th0 + 1e-5:
                    continue

                dxh, dyh = ph["x2_m"] - ph["x1_m"], ph["y2_m"] - ph["y1_m"]
                t_proj = ((xv - ph["x1_m"]) * dxh + (yv - ph["y1_m"]) * dyh) / max(lh * lh, 1e-12)
                t_proj_c = max(th0, min(th1, t_proj))
                xh_p, yh_p, _, _, _ = _pipe_point_3d(ph, t_proj_c)
                hc_min_2d = math.hypot(xh_p - xv, yh_p - yv) - od_sum_half
                if hc_min_2d >= min_horizontal_clearance_m - 1e-6:
                    continue

                # Minimize exact 3D outer-wall clearance AND enforce `hc(t) >= min_horizontal_clearance_m`
                # across the full Z-overlap interval `I_z = {t : zh_bot(t) <= zv_top and zh_top(t) >= zv_bot}`
                # and vertical-clearance band `I_v = {t : vc(t) < min_vertical_clearance_m}`.
                xh0, yh0, zch0, _, _ = _pipe_point_3d(ph, th0)
                xh1, yh1, zch1, _, _ = _pipe_point_3d(ph, th1)
                _, _, _, zhb_full0, zht_full0 = _pipe_point_3d(ph, 0.0)
                _, _, _, zhb_full1, zht_full1 = _pipe_point_3d(ph, 1.0)
                s_seg3, _, _ = _closest_points_segments_nd(
                    (xh0, yh0, zch0),
                    (xh1, yh1, zch1),
                    (xv, yv, zv_bot),
                    (xv, yv, zv_top),
                )
                t_cand_set: list[float] = [th0, th1, t_proj_c, th0 + s_seg3 * (th1 - th0)]
                dz_inv = ph["z2_invert_m"] - ph["z1_invert_m"]
                if abs(dz_inv) > 1e-9:
                    for t_zroot in ((zv_top - zhb_full0) / dz_inv, (zv_bot - zht_full0) / dz_inv):
                        if th0 <= t_zroot <= th1:
                            t_cand_set.append(t_zroot)

                def _vh_clearance_at(t_val: float) -> tuple[float, float, float]:
                    xh_i, yh_i, _, zh_bot_i, zh_top_i = _pipe_point_3d(ph, t_val)
                    hc_i = math.hypot(xh_i - xv, yh_i - yv) - od_sum_half
                    vc_i = max(zh_bot_i - zv_top, zv_bot - zh_top_i)
                    w3_i = (
                        max(hc_i, vc_i)
                        if (hc_i <= 0.0 and vc_i <= 0.0)
                        else math.hypot(max(0.0, hc_i), max(0.0, vc_i))
                    )
                    return w3_i, hc_i, vc_i

                lo_t, hi_t = th0, th1
                for _ in range(60):
                    m1 = lo_t + (hi_t - lo_t) / 3.0
                    m2 = hi_t - (hi_t - lo_t) / 3.0
                    if _vh_clearance_at(m1)[0] <= _vh_clearance_at(m2)[0]:
                        hi_t = m2
                    else:
                        lo_t = m1
                t_cand_set.append(0.5 * (lo_t + hi_t))

                # Exact Z-overlap interval `I_z` (`vc(t) <= 0`) and vertical-clearance band `I_v` (`vc(t) < min_v`)
                iz_span = _clip_linear_band_1d(zhb_full0, zhb_full1, hi=zv_top, t_bounds=(th0, th1))
                if iz_span is not None:
                    iz_span = _clip_linear_band_1d(zht_full0, zht_full1, lo=zv_bot, t_bounds=iz_span)
                iv_span = _clip_linear_band_1d(
                    zhb_full0,
                    zhb_full1,
                    hi=zv_top + min_vertical_clearance_m - 1e-6,
                    t_bounds=(th0, th1),
                )
                if iv_span is not None:
                    iv_span = _clip_linear_band_1d(
                        zht_full0,
                        zht_full1,
                        lo=zv_bot - min_vertical_clearance_m + 1e-6,
                        t_bounds=iv_span,
                    )
                if iz_span is not None:
                    t_cand_set.extend((iz_span[0], iz_span[1], max(iz_span[0], min(iz_span[1], t_proj))))
                if iv_span is not None:
                    t_cand_set.extend((iv_span[0], iv_span[1], max(iv_span[0], min(iv_span[1], t_proj))))

                t_best = min(t_cand_set, key=lambda tv: _vh_clearance_at(tv)[0])
                w3_vh, hc_vh, vc_vh = _vh_clearance_at(t_best)
                rep_t = t_best
                vh_code: str | None = None

                if w3_vh <= 0.0:
                    ok_vh = False
                    req_vh = min_vertical_clearance_m if hc_vh <= 0.0 else min_horizontal_clearance_m
                    vh_code = "PIPE_3D_CLASH"
                elif iz_span is not None and _vh_clearance_at(max(iz_span[0], min(iz_span[1], t_proj)))[1] < min_horizontal_clearance_m - 1e-6:
                    rep_t = max(iz_span[0], min(iz_span[1], t_proj))
                    w3_vh, hc_vh, vc_vh = _vh_clearance_at(rep_t)
                    vc_vh = max(0.0, vc_vh)
                    ok_vh = False
                    req_vh = min_horizontal_clearance_m
                    vh_code = "PIPE_3D_CLASH" if hc_vh <= 0.0 else "PIPE_HORIZONTAL_CLEARANCE_LOW"
                elif iv_span is not None and _vh_clearance_at(max(iv_span[0], min(iv_span[1], t_proj)))[1] < min_horizontal_clearance_m - 1e-6:
                    t_v_crit = max(iv_span[0], min(iv_span[1], t_proj))
                    w3_vc, hc_vc, vc_vc = _vh_clearance_at(t_v_crit)
                    ok_vh = False
                    if hc_vh <= 0.0 or w3_vh < min_vertical_clearance_m - 1e-6:
                        req_vh = min_vertical_clearance_m
                        vh_code = "PIPE_VERTICAL_CLEARANCE_LOW"
                    else:
                        rep_t = t_v_crit
                        w3_vh, hc_vh, vc_vh = w3_vc, hc_vc, vc_vc
                        req_vh = min_horizontal_clearance_m
                        vh_code = "PIPE_HORIZONTAL_CLEARANCE_LOW"
                else:
                    ok_vh = True
                    req_vh = min_vertical_clearance_m

                xh_rep, yh_rep, _, zhb_rep, zht_rep = _pipe_point_3d(ph, rep_t)
                rep_x = xv if hc_vh <= 0.0 else xh_rep
                rep_y = yv if hc_vh <= 0.0 else yh_rep
                gb_vh_iss: dict[str, Any] | None = None
                if hc_min_2d <= 0.0:
                    _, _, _, zhb_p, zht_p = _pipe_point_3d(ph, t_proj_c)
                    gb_vh_iss = _check_potable_below_sewer(
                        pa,
                        pb,
                        z1_bot=zv_bot if pa["is_vertical"] else zhb_p,
                        z1_top=zv_top if pa["is_vertical"] else zht_p,
                        z2_bot=zv_bot if pb["is_vertical"] else zhb_p,
                        z2_top=zv_top if pb["is_vertical"] else zht_p,
                        xm=xv,
                        ym=yv,
                        clear_v_val=vc_vh,
                        kind_lbl="vertical_riser_crossing",
                    )
                    if gb_vh_iss is not None:
                        ok_vh = False

                rec_vh = {
                    "kind": "vertical_riser_crossing" if hc_vh <= 0.0 else "vertical_riser_proximity",
                    "pipes": [pa["id"], pb["id"]],
                    "x_m": round(rep_x, 2),
                    "y_m": round(rep_y, 2),
                    "horizontal_clear_m": round(hc_vh, 3),
                    "vertical_clear_m": round(vc_vh, 3),
                    "outer_wall_clear_m": round(w3_vh, 3),
                    "required_clear_m": round(req_vh, 3),
                    "ok": ok_vh,
                }
                crossings.append(rec_vh)
                if vh_code is not None:
                    issues.append({"code": vh_code, **{k: v for k, v in rec_vh.items() if k != "ok"}})
                if gb_vh_iss is not None:
                    issues.append(gb_vh_iss)
                continue

            # 1. Collinear / nearly parallel (`sin_theta <= 1e-3`) longitudinal overlap
            ov = _segment_collinear_overlap_2d(
                pa["x1_m"], pa["y1_m"], pa["x2_m"], pa["y2_m"],
                pb["x1_m"], pb["y1_m"], pb["x2_m"], pb["y2_m"],
            )
            if ov is not None:
                ax_s, ay_s, az_s, _, _ = _pipe_point_3d(pa, ov["ta_start"])
                ax_e, ay_e, az_e, _, _ = _pipe_point_3d(pa, ov["ta_end"])
                bx_s, by_s, bz_s, _, _ = _pipe_point_3d(pb, ov["tb_start"])
                bx_e, by_e, bz_e, _, _ = _pipe_point_3d(pb, ov["tb_end"])
                s3_ov, t3_ov, dist_3d_ov = _closest_points_segments_nd(
                    (ax_s, ay_s, az_s),
                    (ax_e, ay_e, az_e),
                    (bx_s, by_s, bz_s),
                    (bx_e, by_e, bz_e),
                )
                min_w3 = dist_3d_ov - od_sum_half
                horiz_wall_clear = ov["perp_dist_m"] - od_sum_half

                if horiz_wall_clear < min_horizontal_clearance_m - 1e-6 or min_w3 < min_vertical_clearance_m - 1e-6:
                    ta_crit = ov["ta_start"] + s3_ov * (ov["ta_end"] - ov["ta_start"])
                    tb_crit = ov["tb_start"] + t3_ov * (ov["tb_end"] - ov["tb_start"])
                    xc_a, yc_a, zc_a, za_b_ov, za_t_ov = _pipe_point_3d(pa, ta_crit)
                    xc_b, yc_b, zc_b, zb_b_ov, zb_t_ov = _pipe_point_3d(pb, tb_crit)
                    dz_s = az_s - bz_s
                    dz_e = az_e - bz_e
                    min_cv = (-od_sum_half) if (dz_s * dz_e <= 0.0) else (min(abs(dz_s), abs(dz_e)) - od_sum_half)

                    # Parallel/collinear buried pipes MUST satisfy `min_horizontal_clearance_m` independently
                    # (never relax 0.50 m trench separation to 0.15 m via `max(horiz, vert)` on side-by-side pipes!).
                    req_clear = min_horizontal_clearance_m
                    ok_ov = bool(
                        horiz_wall_clear >= min_horizontal_clearance_m - 1e-6
                        and min_w3 >= min_vertical_clearance_m - 1e-6
                    )
                    crit_x = 0.5 * (xc_a + xc_b) if min_w3 <= 0.0 else ov["mid_x_m"]
                    crit_y = 0.5 * (yc_a + yc_b) if min_w3 <= 0.0 else ov["mid_y_m"]
                    gb_ov_iss = (
                        _check_potable_below_sewer(
                            pa,
                            pb,
                            z1_bot=za_b_ov,
                            z1_top=za_t_ov,
                            z2_bot=zb_b_ov,
                            z2_top=zb_t_ov,
                            xm=crit_x,
                            ym=crit_y,
                            clear_v_val=min_cv,
                            kind_lbl="collinear_overlap",
                        )
                        if horiz_wall_clear <= 0.0
                        else None
                    )
                    if gb_ov_iss is not None:
                        ok_ov = False
                    rec_ov = {
                        "kind": "collinear_overlap",
                        "pipes": [pa["id"], pb["id"]],
                        "overlap_length_m": round(ov["overlap_length_m"], 3),
                        "horizontal_offset_m": round(ov["perp_dist_m"], 3),
                        "horizontal_clear_m": round(horiz_wall_clear, 3),
                        "x_m": round(crit_x, 2),
                        "y_m": round(crit_y, 2),
                        "vertical_clear_m": round(min_cv, 3),
                        "outer_wall_clear_m": round(min_w3, 3),
                        "required_clear_m": round(req_clear, 3),
                        "ok": ok_ov,
                    }
                    crossings.append(rec_ov)
                    if not ok_ov:
                        ov_code = (
                            "PIPE_3D_CLASH"
                            if min_w3 <= 0.0
                            else (
                                "PIPE_HORIZONTAL_CLEARANCE_LOW"
                                if horiz_wall_clear > 0.0
                                else "PIPE_COLLINEAR_CLEARANCE_LOW"
                            )
                        )
                        issues.append(
                            {
                                "code": ov_code,
                                "kind": "collinear_overlap",
                                "pipes": [pa["id"], pb["id"]],
                                "overlap_length_m": round(ov["overlap_length_m"], 3),
                                "horizontal_clear_m": round(horiz_wall_clear, 3),
                                "x_m": round(crit_x, 2),
                                "y_m": round(crit_y, 2),
                                "vertical_clear_m": round(min_cv, 3),
                                "outer_wall_clear_m": round(min_w3, 3),
                                "required_clear_m": round(req_clear, 3),
                            }
                        )
                    if gb_ov_iss is not None:
                        issues.append(gb_ov_iss)
                continue

            # Determine active non-manhole-collar subsegments
            active = _active_pipe_intervals(
                pa,
                pb,
                min_horizontal_clearance_m=min_horizontal_clearance_m,
            )
            if active is None:
                continue
            ta0, ta1, tb0, tb1 = active
            ax0, ay0, az0, _, _ = _pipe_point_3d(pa, ta0)
            ax1, ay1, az1, _, _ = _pipe_point_3d(pa, ta1)
            bx0, by0, bz0, _, _ = _pipe_point_3d(pb, tb0)
            bx1, by1, bz1, _, _ = _pipe_point_3d(pb, tb1)

            # Exact 3D closest centerline points on active subsegments
            s3, t3, dist_3d = _closest_points_segments_nd(
                (ax0, ay0, az0),
                (ax1, ay1, az1),
                (bx0, by0, bz0),
                (bx1, by1, bz1),
            )
            min_w3 = dist_3d - od_sum_half

            # 2. Proper 2D centerline intersection on active subsegments
            hit = _segment_intersection_2d(ax0, ay0, ax1, ay1, bx0, by0, bx1, by1)
            if hit is not None:
                ix, iy, s_hit, t_hit = hit
                ta_hit = ta0 + s_hit * (ta1 - ta0)
                tb_hit = tb0 + t_hit * (tb1 - tb0)
                _, _, zac_h, za_bot, za_top = _pipe_point_3d(pa, ta_hit)
                _, _, zbc_h, zb_bot, zb_top = _pipe_point_3d(pb, tb_hit)
                clear_v = (za_bot - zb_top) if zac_h >= zbc_h else (zb_bot - za_top)
                clear_ok = bool(clear_v >= min_vertical_clearance_m - 1e-6 and min_w3 >= min_vertical_clearance_m - 1e-6)
                gb_cross_iss = _check_potable_below_sewer(
                    pa,
                    pb,
                    z1_bot=za_bot,
                    z1_top=za_top,
                    z2_bot=zb_bot,
                    z2_top=zb_top,
                    xm=ix,
                    ym=iy,
                    clear_v_val=clear_v,
                    kind_lbl="crossing",
                )
                ok_cross = bool(clear_ok and gb_cross_iss is None)
                rec = {
                    "kind": "crossing",
                    "pipes": [pa["id"], pb["id"]],
                    "x_m": round(ix, 2),
                    "y_m": round(iy, 2),
                    "vertical_clear_m": round(clear_v, 3),
                    "outer_wall_clear_m": round(min_w3, 3),
                    "required_clear_m": round(min_vertical_clearance_m, 3),
                    "ok": ok_cross,
                }
                crossings.append(rec)
                if not clear_ok:
                    issues.append(
                        {
                            "code": "PIPE_3D_CLASH" if min(clear_v, min_w3) <= 0.0 else "PIPE_VERTICAL_CLEARANCE_LOW",
                            "kind": "crossing",
                            "pipes": [pa["id"], pb["id"]],
                            "x_m": round(ix, 2),
                            "y_m": round(iy, 2),
                            "vertical_clear_m": round(clear_v, 3),
                            "outer_wall_clear_m": round(min_w3, 3),
                            "required_clear_m": round(min_vertical_clearance_m, 3),
                        }
                    )
                if gb_cross_iss is not None:
                    issues.append(gb_cross_iss)
                continue

            # 3. Micro-angle companion / skew non-intersecting 3D & 2D+Z clearance envelope
            trench_active = _active_pipe_intervals(
                pa,
                pb,
                min_horizontal_clearance_m=min_horizontal_clearance_m,
                trench_collar=True,
            )
            if trench_active is None:
                if min_w3 >= min_vertical_clearance_m - 1e-6:
                    continue
                tax0, tay0, taz0, tax1, tay1, taz1 = ax0, ay0, az0, ax1, ay1, az1
                tbx0, tby0, tbz0, tbx1, tby1, tbz1 = bx0, by0, bz0, bx1, by1, bz1
                tta0, tta1, ttb0, ttb1 = ta0, ta1, tb0, tb1
            else:
                tta0, tta1, ttb0, ttb1 = trench_active
                tax0, tay0, taz0, _, _ = _pipe_point_3d(pa, tta0)
                tax1, tay1, taz1, _, _ = _pipe_point_3d(pa, tta1)
                tbx0, tby0, tbz0, _, _ = _pipe_point_3d(pb, ttb0)
                tbx1, tby1, tbz1, _, _ = _pipe_point_3d(pb, ttb1)

            s2, t2, dist_2d = _closest_points_segments_nd(
                (tax0, tay0),
                (tax1, tay1),
                (tbx0, tby0),
                (tbx1, tby1),
            )
            min_h_clear = dist_2d - od_sum_half
            if min_h_clear >= min_horizontal_clearance_m - 1e-6 and min_w3 >= min_vertical_clearance_m - 1e-6:
                continue

            h_scale = max(1e-3, od_sum_half + max(0.0, min_horizontal_clearance_m))
            v_scale = max(1e-3, od_sum_half + max(0.0, min_vertical_clearance_m))
            s_aniso, t_aniso, _ = _closest_points_segments_nd(
                (tax0 / h_scale, tay0 / h_scale, taz0 / v_scale),
                (tax1 / h_scale, tay1 / h_scale, taz1 / v_scale),
                (tbx0 / h_scale, tby0 / h_scale, tbz0 / v_scale),
                (tbx1 / h_scale, tby1 / h_scale, tbz1 / v_scale),
            )

            # Map `s3, t3` (from tight manhole-wall interval) and trench probes into unified `(ta_p, tb_p)` pairs
            param_pairs: list[tuple[float, float]] = [
                (ta0 + s3 * (ta1 - ta0), tb0 + t3 * (tb1 - tb0)),
                (tta0 + s2 * (tta1 - tta0), ttb0 + t2 * (ttb1 - ttb0)),
                (tta0 + s_aniso * (tta1 - tta0), ttb0 + t_aniso * (ttb1 - ttb0)),
            ]
            dux, duy, duz = tbx1 - tbx0, tby1 - tby0, tbz1 - tbz0
            c_aniso = (dux / h_scale) ** 2 + (duy / h_scale) ** 2 + (duz / v_scale) ** 2
            for k_grid in range(17):
                sg = k_grid / 16.0
                pxg = tax0 + sg * (tax1 - tax0)
                pyg = tay0 + sg * (tay1 - tay0)
                pzg = taz0 + sg * (taz1 - taz0)
                if c_aniso > 1e-12:
                    num = (
                        (pxg - tbx0) * dux / (h_scale * h_scale)
                        + (pyg - tby0) * duy / (h_scale * h_scale)
                        + (pzg - tbz0) * duz / (v_scale * v_scale)
                    )
                    tg = max(0.0, min(1.0, num / c_aniso))
                else:
                    tg = 0.0
                param_pairs.append((tta0 + sg * (tta1 - tta0), ttb0 + tg * (ttb1 - ttb0)))

            worst_margin = float("inf")
            crit_pair = param_pairs[0]
            crit_dh = dist_2d
            crit_hc = min_h_clear
            crit_vc = 0.0
            crit_req = min_vertical_clearance_m
            crit_mx = 0.5 * (ax0 + bx0)
            crit_my = 0.5 * (ay0 + by0)

            for idx_probe, (ta_p, tb_p) in enumerate(param_pairs):
                xa_p, ya_p, zac_p, _, _ = _pipe_point_3d(pa, ta_p)
                xb_p, yb_p, zbc_p, _, _ = _pipe_point_3d(pb, tb_p)
                dh_p = math.hypot(xa_p - xb_p, ya_p - yb_p)
                hc_p = dh_p - od_sum_half
                vc_p = abs(zac_p - zbc_p) - od_sum_half
                w3_p = math.hypot(dh_p, zac_p - zbc_p) - od_sum_half

                # Probe 0 is from tight chamber-wall interval: only penalize 3D wall clash / vertical overhang
                if idx_probe == 0 and (ta_p < tta0 - 1e-6 or ta_p > tta1 + 1e-6 or tb_p < ttb0 - 1e-6 or tb_p > ttb1 + 1e-6):
                    if hc_p <= 0.0 or w3_p < min_vertical_clearance_m - 1e-6:
                        req_p = min_vertical_clearance_m
                        eff_p = min(vc_p, w3_p)
                    else:
                        continue
                else:
                    # Non-crossing companion/skew buried trenches MUST independently satisfy horizontal trench clearance!
                    req_p = min_horizontal_clearance_m
                    eff_p = hc_p

                margin_p = min(eff_p - req_p, w3_p - min_vertical_clearance_m)
                if margin_p < worst_margin:
                    worst_margin = margin_p
                    crit_pair = (ta_p, tb_p)
                    crit_dh = dh_p
                    crit_hc = hc_p
                    crit_vc = vc_p
                    crit_req = req_p
                    crit_mx = 0.5 * (xa_p + xb_p)
                    crit_my = 0.5 * (ya_p + yb_p)

            ok_prox = bool(worst_margin >= -1e-6 and min_w3 >= min_vertical_clearance_m - 1e-6)
            if min_w3 <= 0.0:
                prox_code = "PIPE_3D_CLASH"
            elif crit_hc <= 0.0 or min_w3 < min_vertical_clearance_m - 1e-6:
                prox_code = "PIPE_VERTICAL_CLEARANCE_LOW"
            else:
                prox_code = "PIPE_HORIZONTAL_CLEARANCE_LOW"

            rec_prox = {
                "kind": "skew_proximity",
                "pipes": [pa["id"], pb["id"]],
                "x_m": round(crit_mx, 2),
                "y_m": round(crit_my, 2),
                "ta": round(crit_pair[0], 4),
                "tb": round(crit_pair[1], 4),
                "horizontal_offset_m": round(crit_dh, 3),
                "horizontal_clear_m": round(crit_hc, 3),
                "vertical_clear_m": round(crit_vc, 3),
                "outer_wall_clear_m": round(min_w3, 3),
                "required_clear_m": round(crit_req, 3),
                "ok": ok_prox,
            }
            crossings.append(rec_prox)
            if not ok_prox:
                issues.append(
                    {
                        "code": prox_code,
                        "kind": "skew_proximity",
                        "pipes": [pa["id"], pb["id"]],
                        "x_m": round(crit_mx, 2),
                        "y_m": round(crit_my, 2),
                        "horizontal_clear_m": round(crit_hc, 3),
                        "vertical_clear_m": round(crit_vc, 3),
                        "outer_wall_clear_m": round(min_w3, 3),
                        "required_clear_m": round(crit_req, 3),
                    }
                )

    # 4. Check pipe intrusion across rectangular & circular tank footprints (outer-wall radius + Z-range + nozzle collar)
    if tanks:
        for t_idx, tk in enumerate(tanks):
            t_spec = _parse_tank_spec(tk, t_idx)
            if t_spec is None:
                continue
            tk_id = t_spec["id"]
            tk_name = t_spec["name"]
            z_tk_bot = t_spec["z_bot_m"]
            z_tk_top = t_spec["z_top_m"]

            def _signed_boundary_and_outward_normal(px: float, py: float) -> tuple[float, float, float]:
                """Return `(signed_outside_dist_m, nx, ny)` where `signed_outside_dist_m == 0` on outer tank wall."""
                if t_spec["shape"] == "circular":
                    dx_c = px - t_spec["cx_m"]
                    dy_c = py - t_spec["cy_m"]
                    d_c = math.hypot(dx_c, dy_c)
                    if d_c > 1e-9:
                        return d_c - t_spec["r_m"], dx_c / d_c, dy_c / d_c
                    return -t_spec["r_m"], 1.0, 0.0
                rx0_b, ry0_b, rx1_b, ry1_b = t_spec["bbox"]
                dx_out = max(rx0_b - px, 0.0, px - rx1_b)
                dy_out = max(ry0_b - py, 0.0, py - ry1_b)
                if dx_out > 0.0 or dy_out > 0.0:
                    d_out = math.hypot(dx_out, dy_out)
                    nx = (1.0 if px > rx1_b else (-1.0 if px < rx0_b else 0.0)) * (dx_out / max(d_out, 1e-9))
                    ny = (1.0 if py > ry1_b else (-1.0 if py < ry0_b else 0.0)) * (dy_out / max(d_out, 1e-9))
                    return d_out, nx, ny
                # Inside rectangle: signed distance to nearest face
                dists = (
                    (px - rx0_b, -1.0, 0.0),
                    (rx1_b - px, 1.0, 0.0),
                    (py - ry0_b, 0.0, -1.0),
                    (ry1_b - py, 0.0, 1.0),
                )
                d_in, nx_f, ny_f = min(dists, key=lambda it: it[0])
                return -d_in, nx_f, ny_f

            for p_rec in norm_pipes:
                r_pipe = 0.5 * p_rec["outer_d_m"]
                hlen = math.hypot(p_rec["x2_m"] - p_rec["x1_m"], p_rec["y2_m"] - p_rec["y1_m"])

                if p_rec["is_vertical"]:
                    sd0, _, _ = _signed_boundary_and_outward_normal(p_rec["x1_m"], p_rec["y1_m"])
                    if sd0 >= r_pipe - 1e-4:
                        continue
                    zv_b = min(p_rec["z1_invert_m"], p_rec["z2_invert_m"])
                    zv_t = max(p_rec["z1_invert_m"], p_rec["z2_invert_m"])
                    if zv_t < z_tk_bot - min_vertical_clearance_m + 1e-6 or zv_b > z_tk_top + min_vertical_clearance_m - 1e-6:
                        continue
                    tc_item = {
                        "code": "PIPE_TANK_FOOTPRINT_CLASH",
                        "pipe_id": p_rec["id"],
                        "tank_id": tk_id,
                        "tank_name": tk_name,
                        "x_m": round(p_rec["x1_m"], 2),
                        "y_m": round(p_rec["y1_m"], 2),
                        "intrusion_length_m": round(max(0.01, r_pipe - sd0), 3),
                    }
                    tank_clashes.append(tc_item)
                    issues.append(tc_item)
                    continue

                ux_p = (p_rec["x2_m"] - p_rec["x1_m"]) / hlen
                uy_p = (p_rec["y2_m"] - p_rec["y1_m"]) / hlen
                t_a, t_b = 0.0, 1.0
                sd_start, nx_s, ny_s = _signed_boundary_and_outward_normal(p_rec["x1_m"], p_rec["y1_m"])
                if abs(sd_start) <= 0.45 and (ux_p * nx_s + uy_p * ny_s) >= 0.35:
                    t_a = min(0.45, (r_pipe + 0.30) / hlen)
                sd_end, nx_e, ny_e = _signed_boundary_and_outward_normal(p_rec["x2_m"], p_rec["y2_m"])
                if abs(sd_end) <= 0.45 and (-ux_p * nx_e - uy_p * ny_e) >= 0.35:
                    t_b = max(t_a + 1e-4, 1.0 - min(0.45, (r_pipe + 0.30) / hlen))
                if t_b <= t_a + 1e-5:
                    continue

                sx1_p = p_rec["x1_m"] + t_a * (p_rec["x2_m"] - p_rec["x1_m"])
                sy1_p = p_rec["y1_m"] + t_a * (p_rec["y2_m"] - p_rec["y1_m"])
                sx2_p = p_rec["x1_m"] + t_b * (p_rec["x2_m"] - p_rec["x1_m"])
                sy2_p = p_rec["y1_m"] + t_b * (p_rec["y2_m"] - p_rec["y1_m"])
                sub_len = (t_b - t_a) * hlen

                if t_spec["shape"] == "circular":
                    clip = _segment_circle_clip_2d(
                        sx1_p,
                        sy1_p,
                        sx2_p,
                        sy2_p,
                        t_spec["cx_m"],
                        t_spec["cy_m"],
                        t_spec["r_m"] + r_pipe - 1e-4,
                    )
                else:
                    rx0_b, ry0_b, rx1_b, ry1_b = t_spec["bbox"]
                    clip = _segment_rect_clip_2d(
                        sx1_p,
                        sy1_p,
                        sx2_p,
                        sy2_p,
                        rx0_b - r_pipe + 1e-4,
                        ry0_b - r_pipe + 1e-4,
                        rx1_b + r_pipe - 1e-4,
                        ry1_b + r_pipe - 1e-4,
                    )
                if clip is None:
                    continue
                s_in, s_out = clip
                intr_len = (s_out - s_in) * sub_len
                if intr_len <= 0.05:
                    continue

                t_in = t_a + s_in * (t_b - t_a)
                t_out = t_a + s_out * (t_b - t_a)
                t_mid = 0.5 * (t_in + t_out)

                # For rectangular tanks, verify true rounded-corner distance `< r_pipe` so outer corner bevels don't false-positive
                if t_spec["shape"] == "rectangular":
                    min_sd = min(
                        _signed_boundary_and_outward_normal(
                            p_rec["x1_m"] + tt * (p_rec["x2_m"] - p_rec["x1_m"]),
                            p_rec["y1_m"] + tt * (p_rec["y2_m"] - p_rec["y1_m"]),
                        )[0]
                        for tt in (t_in, 0.5 * (t_in + t_mid), t_mid, 0.5 * (t_mid + t_out), t_out)
                    )
                    if min_sd >= r_pipe - 1e-4:
                        continue

                # Verify vertical Z-interval overlap against `[z_tk_bot - min_vertical_clearance_m, z_tk_top + min_vertical_clearance_m]`
                _, _, _, zb_in, zt_in = _pipe_point_3d(p_rec, t_in)
                _, _, _, zb_out, zt_out = _pipe_point_3d(p_rec, t_out)
                p_z_min = min(zb_in, zb_out)
                p_z_max = max(zt_in, zt_out)
                if p_z_max < z_tk_bot - min_vertical_clearance_m + 1e-6 or p_z_min > z_tk_top + min_vertical_clearance_m - 1e-6:
                    continue

                ix_m = p_rec["x1_m"] + t_mid * (p_rec["x2_m"] - p_rec["x1_m"])
                iy_m = p_rec["y1_m"] + t_mid * (p_rec["y2_m"] - p_rec["y1_m"])
                tc_item = {
                    "code": "PIPE_TANK_FOOTPRINT_CLASH",
                    "pipe_id": p_rec["id"],
                    "tank_id": tk_id,
                    "tank_name": tk_name,
                    "x_m": round(ix_m, 2),
                    "y_m": round(iy_m, 2),
                    "intrusion_length_m": round(intr_len, 3),
                }
                tank_clashes.append(tc_item)
                issues.append(tc_item)

    return {
        "status": "passed" if not issues else "failed",
        "passed": len(issues) == 0,
        "pipe_count": len(norm_pipes),
        "manhole_count": len(manholes),
        "crossing_count": len(crossings),
        "tank_clash_count": len(tank_clashes),
        "pipes": norm_pipes,
        "manholes": manholes,
        "crossings": crossings,
        "tank_clashes": tank_clashes,
        "issues": issues,
    }


def _select_uniform_site_scale(span_x_m: float, span_y_m: float, avail_w_mm: float, avail_h_mm: float) -> tuple[int, float]:
    """Choose a standard engineering site scale `1:M` (`mm_per_m = 1000 / M`) that uniformly fits `(span_x_m, span_y_m)`."""
    raw_mm_per_m = min(avail_w_mm / max(span_x_m, 1.0), avail_h_mm / max(span_y_m, 1.0))
    min_denom = 1000.0 / max(raw_mm_per_m, 1e-6)
    for denom in _STD_SITE_SCALES:
        if float(denom) >= min_denom - 1e-6:
            return denom, 1000.0 / float(denom)
    denom_large = int(math.ceil(min_denom / 500.0) * 500)
    return max(500, denom_large), 1000.0 / float(max(500, denom_large))


def _draw_north_arrow(msp: Any, cx: float, cy: float, r: float = 3.6) -> None:
    """Draw standard GB/T north arrow symbol inside the plan viewport."""
    msp.add_circle((cx, cy), r, dxfattribs={"layer": "FRAME"})
    msp.add_lwpolyline(
        [
            (cx, cy + r + 1.2),
            (cx - 0.45 * r, cy - 0.65 * r),
            (cx, cy - 0.20 * r),
            (cx + 0.45 * r, cy - 0.65 * r),
            (cx, cy + r + 1.2),
        ],
        dxfattribs={"layer": "FRAME"},
    )
    msp.add_text("N", dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 2.3}).set_placement((cx - 0.9, cy + r + 1.6))


def generate_wwtp_yard_piping_bundle(
    spec: Mapping[str, Any] | None = None,
    output_dir: Path | str = Path("output/wwtp_yard"),
    *,
    stem: str = "wwtp_yard_piping",
) -> dict[str, Any]:
    """Generate an audited A3 WWTP yard piping plan DXF + manhole coordinate/invert schedule + clash report."""
    clean_stem = _validate_safe_wwtp_stem(stem)
    cfg = dict(spec or {})
    out_dir = Path(output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    ground_m, _, elevation_datum, _, _ = _resolve_wwtp_datum_and_defaults(cfg)
    tanks = list(cfg.get("tanks") if "tanks" in cfg and cfg["tanks"] is not None else DEFAULT_YARD_TANKS)
    if "pipes" in cfg and cfg["pipes"] is not None:
        pipes = list(cfg["pipes"])
    else:
        pipes = [
            {
                **p,
                "z1_invert_m": round(float(p["z1_invert_m"]) + ground_m, 4),
                "z2_invert_m": round(float(p["z2_invert_m"]) + ground_m, 4),
            }
            for p in DEFAULT_YARD_PIPES
        ]
    min_clear = float(cfg.get("min_vertical_clearance_m", 0.15))
    min_h_clear = float(cfg.get("min_horizontal_clearance_m", 0.50))
    min_slope = float(cfg.get("min_gravity_slope_permille", 1.0))

    clash_audit = audit_yard_piping_clashes(
        pipes,
        tanks=tanks,
        min_vertical_clearance_m=min_clear,
        min_horizontal_clearance_m=min_h_clear,
        min_gravity_slope_permille=min_slope,
    )

    doc = ezdxf.new("R2018")
    doc.units = 4  # mm
    for lname, col, lw in (
        ("FRAME", 7, 50),
        ("TANK", 4, 35),
        ("PIPE_WW", 1, 40),
        ("PIPE_SLUDGE", 6, 30),
        ("MANHOLE", 3, 25),
        ("SCHEDULE", 7, 18),
        ("TEXT", 7, 18),
    ):
        doc.layers.add(lname, color=col, lineweight=lw)
    if "ENV_ZH" not in doc.styles:
        doc.styles.add("ENV_ZH", font="SimSun.ttf")

    msp = doc.modelspace()
    W, H = 420.0, 297.0
    msp.add_lwpolyline([(0, 0), (W, 0), (W, H), (0, H), (0, 0)], dxfattribs={"layer": "FRAME"})
    msp.add_lwpolyline([(25, 10), (W - 10, 10), (W - 10, H - 10), (25, H - 10), (25, 10)], dxfattribs={"layer": "FRAME"})

    # Left plan viewport [32..282, 54..275] with inner padding for annotations and north arrow
    vp_x0, vp_y0, vp_x1, vp_y1 = 32.0, 54.0, 282.0, 275.0
    msp.add_lwpolyline(
        [(vp_x0, vp_y0), (vp_x1, vp_y0), (vp_x1, vp_y1), (vp_x0, vp_y1), (vp_x0, vp_y0)],
        dxfattribs={"layer": "FRAME"},
    )

    xs_world: list[float] = []
    ys_world: list[float] = []
    parsed_tanks: list[dict[str, Any]] = []
    for t_idx, t in enumerate(tanks):
        t_parsed = _parse_tank_spec(t, t_idx)
        if t_parsed is None:
            continue
        parsed_tanks.append(t_parsed)
        bx0_t, by0_t, bx1_t, by1_t = t_parsed["bbox"]
        xs_world.extend((bx0_t, bx1_t))
        ys_world.extend((by0_t, by1_t))
    for p in clash_audit["pipes"]:
        xs_world.extend((float(p["x1_m"]), float(p["x2_m"])))
        ys_world.extend((float(p["y1_m"]), float(p["y2_m"])))
    for mh in clash_audit["manholes"]:
        xs_world.append(float(mh["x_m"]))
        ys_world.append(float(mh["y_m"]))
    if not xs_world or not ys_world:
        xs_world = [0.0, 200.0]
        ys_world = [0.0, 100.0]

    min_xm, max_xm = min(xs_world), max(xs_world)
    min_ym, max_ym = min(ys_world), max(ys_world)
    span_xm = max(1.0, max_xm - min_xm)
    span_ym = max(1.0, max_ym - min_ym)

    draw_x0, draw_x1 = vp_x0 + 6.0, vp_x1 - 14.0
    draw_y0, draw_y1 = vp_y0 + 6.0, vp_y1 - 18.0
    scale_denom, mm_per_m = _select_uniform_site_scale(span_xm, span_ym, draw_x1 - draw_x0, draw_y1 - draw_y0)
    scale_label = f"1:{scale_denom}"

    cx_m = 0.5 * (min_xm + max_xm)
    cy_m = 0.5 * (min_ym + max_ym)
    vp_cx = 0.5 * (draw_x0 + draw_x1)
    vp_cy = 0.5 * (draw_y0 + draw_y1)

    def _to_sheet(xm: float, ym: float) -> tuple[float, float]:
        return vp_cx + (xm - cx_m) * mm_per_m, vp_cy + (ym - cy_m) * mm_per_m

    # North arrow & plan viewport scale header inside [32..282, 260..275]
    _draw_north_arrow(msp, vp_x0 + 8.0, vp_y1 - 8.5, r=3.4)
    msp.add_text(
        f"总平面管综布置  比例 {scale_label}",
        dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 2.7},
    ).set_placement((vp_x0 + 16.0, vp_y1 - 9.5))

    for t_parsed in parsed_tanks:
        if t_parsed["shape"] == "circular":
            scx, scy = _to_sheet(t_parsed["cx_m"], t_parsed["cy_m"])
            sr = t_parsed["r_m"] * mm_per_m
            msp.add_circle((scx, scy), sr, dxfattribs={"layer": "TANK"})
            t_txt_h = min(2.4, max(1.3, min(sr * 0.45, (1.6 * sr) / max(len(t_parsed["name"]), 4))))
            lx = min(vp_x1 - 16.0, max(vp_x0 + 1.5, scx - 0.55 * sr))
            ly = min(vp_y1 - 14.0, max(vp_y0 + 1.5, scy - 0.35 * t_txt_h))
            msp.add_text(t_parsed["name"], dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": round(t_txt_h, 2)}).set_placement((lx, ly))
        else:
            tx, ty = _to_sheet(t_parsed["x_m"], t_parsed["y_m"])
            tw = t_parsed["w_m"] * mm_per_m
            th = t_parsed["h_m"] * mm_per_m
            msp.add_lwpolyline(
                [(tx, ty), (tx + tw, ty), (tx + tw, ty + th), (tx, ty + th), (tx, ty)],
                dxfattribs={"layer": "TANK"},
            )
            t_txt_h = min(2.4, max(1.3, min(th * 0.28, tw / max(len(t_parsed["name"]), 4))))
            lx = min(vp_x1 - 16.0, max(vp_x0 + 1.5, tx + 1.0))
            ly = min(vp_y1 - 14.0, max(vp_y0 + 1.5, ty + 0.42 * th))
            msp.add_text(t_parsed["name"], dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": round(t_txt_h, 2)}).set_placement((lx, ly))

    mh_r = min(1.8, max(0.85, 0.9 * mm_per_m))
    for p in clash_audit["pipes"]:
        sx1, sy1 = _to_sheet(p["x1_m"], p["y1_m"])
        sx2, sy2 = _to_sheet(p["x2_m"], p["y2_m"])
        pl = "PIPE_SLUDGE" if "污泥" in p["system"] or "SL" in p["id"] else "PIPE_WW"
        msp.add_line((sx1, sy1), (sx2, sy2), dxfattribs={"layer": pl})
        mx, my = 0.5 * (sx1 + sx2), 0.5 * (sy1 + sy2)
        px_lbl = min(vp_x1 - 34.0, max(vp_x0 + 2.0, mx - 8.0))
        py_lbl = min(vp_y1 - 14.0, max(vp_y0 + 2.0, my + 1.6))
        if p.get("is_vertical"):
            if p.get("pressure_pipe"):
                pipe_lbl = f"{p['id']} DN{int(p['dn_mm'])} 压力立管"
            elif float(p.get("drop_m", 0.0)) > 1e-6:
                pipe_lbl = f"{p['id']} DN{int(p['dn_mm'])} 跌水立管"
            elif float(p.get("drop_m", 0.0)) < -1e-6:
                pipe_lbl = f"{p['id']} DN{int(p['dn_mm'])} 逆坡立管"
            else:
                pipe_lbl = f"{p['id']} DN{int(p['dn_mm'])} 立管"
        else:
            pipe_lbl = f"{p['id']} DN{int(p['dn_mm'])} i={p['slope_permille']}‰"
        msp.add_text(
            pipe_lbl,
            dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 1.9},
        ).set_placement((px_lbl, py_lbl))

    for mh in clash_audit["manholes"]:
        mx, my = _to_sheet(mh["x_m"], mh["y_m"])
        msp.add_circle((mx, my), mh_r, dxfattribs={"layer": "MANHOLE"})
        mh_lx = min(vp_x1 - 10.0, max(vp_x0 + 1.5, mx + mh_r + 0.5))
        mh_ly = min(vp_y1 - 14.0, max(vp_y0 + 1.5, my + 0.8))
        msp.add_text(mh["id"], dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 2.0}).set_placement((mh_lx, mh_ly))

    # Right-hand Manhole Coordinate & Invert Schedule (adaptive row height & multi-column split, zero truncation)
    all_manholes = list(clash_audit["manholes"])
    n_mh = len(all_manholes)
    if n_mh <= 16:
        ncols = 1
    elif n_mh <= 44:
        ncols = 2
    else:
        ncols = 3

    rows_per_col = max(1, math.ceil(max(1, n_mh) / ncols))
    bx, bw = 288.0, 118.0  # [288..406] strictly right of plan [32..282] and inside inner border 410
    max_sched_h = 216.0    # keeps schedule in [52..268] strictly above title block y=46 and below inner top y=287
    rh = min(9.5, max_sched_h / float(rows_per_col + 1))
    bh = float(rows_per_col + 1) * rh
    by = max(52.0, 268.0 - bh)
    col_w = bw / float(ncols)
    row_txt_h = min(2.2, max(1.15, 0.38 * rh))

    msp.add_text(
        f"检查井坐标与管底标高表 (共{n_mh}座)",
        dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 3.0},
    ).set_placement((bx + 8.0, by + bh + 3.0))
    msp.add_lwpolyline(
        [(bx, by), (bx + bw, by), (bx + bw, by + bh), (bx, by + bh), (bx, by)],
        dxfattribs={"layer": "SCHEDULE"},
    )
    for c_idx in range(1, ncols):
        cx_div = bx + c_idx * col_w
        msp.add_line((cx_div, by), (cx_div, by + bh), dxfattribs={"layer": "SCHEDULE"})

    # Header separator line
    y_hdr_line = by + bh - rh
    msp.add_line((bx, y_hdr_line), (bx + bw, y_hdr_line), dxfattribs={"layer": "SCHEDULE"})
    for c_idx in range(ncols):
        cx0 = bx + c_idx * col_w
        hdr_text = "井号   X(m)   Y(m)   Z底(m)" if ncols == 1 else "井号 (X,Y) Z底"
        msp.add_text(
            hdr_text,
            dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": round(min(2.3, row_txt_h + 0.15), 2)},
        ).set_placement((cx0 + 2.0, y_hdr_line + 0.28 * rh))

    for idx, mh in enumerate(all_manholes):
        c_idx = idx // rows_per_col
        r_idx = idx % rows_per_col
        cx0 = bx + c_idx * col_w
        ry = by + bh - float(r_idx + 2) * rh
        if r_idx < rows_per_col - 1:
            msp.add_line((cx0, ry), (cx0 + col_w, ry), dxfattribs={"layer": "SCHEDULE"})
        if ncols == 1:
            cell_txt = f"{mh['id']}   X={mh['x_m']:.1f}   Y={mh['y_m']:.1f}   Z底={mh['min_invert_m']:.2f}m"
        else:
            cell_txt = f"{mh['id']} ({mh['x_m']:.1f},{mh['y_m']:.1f}) {mh['min_invert_m']:.2f}"
        msp.add_text(
            cell_txt,
            dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": round(row_txt_h, 2)},
        ).set_placement((cx0 + 1.6, ry + 0.26 * rh))

    title = str(cfg.get("title", "污水处理厂厂区总平管综布置图"))
    drawing_no = str(cfg.get("drawing_no", "ENV-YARD-01"))
    msp.add_lwpolyline([(270, 10), (410, 10), (410, 46), (270, 46), (270, 10)], dxfattribs={"layer": "FRAME"})
    msp.add_text(title, dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 3.4}).set_placement((275, 30))
    msp.add_text(
        f"图号: {drawing_no}  比例: {scale_label}  核验: {clash_audit['status']}",
        dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 2.4},
    ).set_placement((275, 16))

    dxf_path = (out_dir / f"{clean_stem}.dxf").resolve()
    audit_path = (out_dir / f"{clean_stem}-clash-audit.json").resolve()
    dxf_path.relative_to(out_dir)
    audit_path.relative_to(out_dir)
    doc.saveas(dxf_path)
    audit_path.write_text(json.dumps(clash_audit, ensure_ascii=False, indent=2), encoding="utf-8")
    reopened = ezdxf.readfile(dxf_path)
    auditor = reopened.audit()

    bundle_passed = (clash_audit["status"] == "passed") and (len(auditor.errors) == 0)
    return {
        "status": "passed" if bundle_passed else "failed",
        "passed": bundle_passed,
        "title": title,
        "drawing_no": drawing_no,
        "ground_elevation_m": ground_m,
        "elevation_datum": elevation_datum or ("相对标高" if abs(ground_m) < 1e-6 else "绝对高程"),
        "scale": scale_label,
        "scale_mm_per_m": round(mm_per_m, 6),
        "plan_viewport_mm": [vp_x0, vp_y0, vp_x1, vp_y1],
        "schedule_manhole_count": n_mh,
        "schedule_columns": ncols,
        "dxf_path": str(dxf_path),
        "clash_audit_path": str(audit_path),
        "clash_audit": clash_audit,
        "audit_error_count": len(auditor.errors),
    }


def generate_valve_vault_detail_dxf(
    output_dxf: Path | str,
    *,
    dn_mm: int = 600,
    valve_type: str = "法兰偏心半球阀",
    drawing_no: str = "ENV-VV-01",
) -> dict[str, Any]:
    """Generate a reopenable A3 DXF of a standard reinforced-concrete valve vault plan & section detail."""
    if int(dn_mm) <= 0:
        raise ValueError(f"dn_mm must be positive, got {dn_mm}")
    dn_val = int(dn_mm)
    out_path = Path(output_dxf).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    doc = ezdxf.new("R2018")
    doc.units = 4
    for lname, col, lw in (("FRAME", 7, 50), ("WALL", 4, 40), ("PIPE", 1, 35), ("VALVE", 3, 30), ("DIM", 2, 18), ("TEXT", 7, 18)):
        doc.layers.add(lname, color=col, lineweight=lw)
    if "ENV_ZH" not in doc.styles:
        doc.styles.add("ENV_ZH", font="SimSun.ttf")

    msp = doc.modelspace()
    W, H = 420.0, 297.0
    msp.add_lwpolyline([(0, 0), (W, 0), (W, H), (0, H), (0, 0)], dxfattribs={"layer": "FRAME"})
    msp.add_lwpolyline([(25, 10), (W - 10, 10), (W - 10, H - 10), (25, H - 10), (25, 10)], dxfattribs={"layer": "FRAME"})

    clear_L = round(max(2200.0, 2.8 * dn_val + 900.0))
    clear_W = round(max(1800.0, 2.2 * dn_val + 800.0))
    clear_H = float(dn_val) + 1650.0
    wall_t = 250.0

    # Usable A3 drawing band: X in [34..401] (width 367mm), Y in [70..274] (above title block y=46 + caption margin)
    avail_x0, avail_x1 = 34.0, 401.0
    avail_w = avail_x1 - avail_x0
    avail_h = 200.0
    min_view_gap = 26.0

    scale_denom = 100
    for cand_denom in (25, 30, 40, 50, 60, 75, 100):
        sc = 1.0 / float(cand_denom)
        cand_pw = clear_L * sc
        cand_ph = clear_W * sc
        cand_sh = clear_H * sc
        cand_wt = wall_t * sc
        cand_stub = max(9.0, min(16.0, 550.0 * sc))
        cand_span_x = cand_pw + 2.0 * cand_wt + 2.0 * cand_stub
        if 2.0 * cand_span_x + min_view_gap <= avail_w and max(cand_ph, cand_sh) + 2.0 * cand_wt <= avail_h:
            scale_denom = cand_denom
            break
    else:
        raw_need = max(
            (2.0 * (clear_L + 2.0 * wall_t + 1100.0)) / (avail_w - min_view_gap),
            (max(clear_W, clear_H) + 2.0 * wall_t) / avail_h,
        )
        scale_denom = int(math.ceil(raw_need / 10.0) * 10)

    scale = 1.0 / float(scale_denom)
    scale_label = f"1:{scale_denom}"
    pw = clear_L * scale
    ph = clear_W * scale
    sh = clear_H * scale
    wt = wall_t * scale
    stub_mm = max(9.0, min(16.0, 550.0 * scale))

    view_w = pw + 2.0 * wt + 2.0 * stub_mm
    gap_views = max(min_view_gap, min(42.0, 0.40 * (avail_w - 2.0 * view_w)))
    total_used_w = 2.0 * view_w + gap_views
    left_outer_x = avail_x0 + 0.5 * (avail_w - total_used_w)

    mid_y = 174.0
    px = left_outer_x + stub_mm + wt
    py = mid_y - 0.5 * ph
    sx = left_outer_x + view_w + gap_views + stub_mm + wt
    sy = mid_y - 0.5 * sh

    bow_w = min(10.0, max(5.0, 0.12 * pw))
    bow_h = min(7.0, max(3.2, 0.55 * max(dn_val * scale, 8.0)))
    sump_r = min(5.0, max(2.2, 300.0 * scale))
    mh_cover_r = min(14.0, max(3.5, 350.0 * scale))

    # 1. Plan view (left)
    msp.add_lwpolyline(
        [(px - wt, py - wt), (px + pw + wt, py - wt), (px + pw + wt, py + ph + wt), (px - wt, py + ph + wt), (px - wt, py - wt)],
        dxfattribs={"layer": "WALL"},
    )
    msp.add_lwpolyline([(px, py), (px + pw, py), (px + pw, py + ph), (px, py + ph), (px, py)], dxfattribs={"layer": "WALL"})
    cy = py + 0.5 * ph
    msp.add_line((px - wt - stub_mm, cy), (px + pw + wt + stub_mm, cy), dxfattribs={"layer": "PIPE"})
    vx = px + 0.42 * pw
    msp.add_lwpolyline(
        [(vx - bow_w, cy - bow_h), (vx + bow_w, cy + bow_h), (vx + bow_w, cy - bow_h), (vx - bow_w, cy + bow_h), (vx - bow_w, cy - bow_h)],
        dxfattribs={"layer": "VALVE"},
    )
    msp.add_circle((px + 0.82 * pw, py + 0.22 * ph), sump_r, dxfattribs={"layer": "WALL"})
    msp.add_circle((px + 0.20 * pw, py + 0.78 * ph), mh_cover_r, dxfattribs={"layer": "WALL"})
    msp.add_text(
        f"1-1 平面图 (内净 {clear_L:.0f}×{clear_W:.0f}mm  比例 {scale_label})",
        dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 2.8},
    ).set_placement((px - wt, py - wt - 11.0))

    # 2. Section view (right)
    msp.add_lwpolyline(
        [(sx - wt, sy - wt), (sx + pw + wt, sy - wt), (sx + pw + wt, sy + sh + wt), (sx - wt, sy + sh + wt), (sx - wt, sy - wt)],
        dxfattribs={"layer": "WALL"},
    )
    msp.add_lwpolyline([(sx, sy), (sx + pw, sy), (sx + pw, sy + sh), (sx, sy + sh), (sx, sy)], dxfattribs={"layer": "WALL"})
    pcy = sy + (650.0 + 0.5 * dn_val) * scale
    msp.add_line((sx - wt - stub_mm, pcy), (sx + pw + wt + stub_mm, pcy), dxfattribs={"layer": "PIPE"})
    svx = sx + 0.42 * pw
    msp.add_lwpolyline(
        [(svx - bow_w, pcy - bow_h), (svx + bow_w, pcy + bow_h), (svx + bow_w, pcy - bow_h), (svx - bow_w, pcy + bow_h), (svx - bow_w, pcy - bow_h)],
        dxfattribs={"layer": "VALVE"},
    )
    msp.add_line((svx, pcy), (svx, sy + sh - max(3.0, 150.0 * scale)), dxfattribs={"layer": "VALVE"})
    msp.add_text(
        f"A-A 剖面图 (DN{dn_val} {valve_type}+防水套管+伸缩器)",
        dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 2.6},
    ).set_placement((sx - wt, sy - wt - 11.0))

    msp.add_lwpolyline([(270, 10), (410, 10), (410, 46), (270, 46), (270, 10)], dxfattribs={"layer": "FRAME"})
    msp.add_text(f"DN{dn_val} 标准阀门井平剖面大样图", dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 3.4}).set_placement((275, 30))
    msp.add_text(f"图号: {drawing_no}   比例: {scale_label}", dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 2.7}).set_placement((275, 16))

    plan_bbox = [round(px - wt - stub_mm, 2), round(py - wt, 2), round(px + pw + wt + stub_mm, 2), round(py + ph + wt, 2)]
    sec_bbox = [round(sx - wt - stub_mm, 2), round(sy - wt, 2), round(sx + pw + wt + stub_mm, 2), round(sy + sh + wt, 2)]

    doc.saveas(out_path)
    reopened = ezdxf.readfile(out_path)
    auditor = reopened.audit()
    return {
        "status": "passed" if len(auditor.errors) == 0 else "failed",
        "dxf_path": str(out_path),
        "dn_mm": dn_val,
        "scale": scale_label,
        "scale_ratio": round(scale, 6),
        "clear_length_mm": clear_L,
        "clear_width_mm": clear_W,
        "plan_bbox_mm": plan_bbox,
        "section_bbox_mm": sec_bbox,
        "view_gap_mm": round(sec_bbox[0] - plan_bbox[2], 2),
        "audit_error_count": len(auditor.errors),
    }


def _forward_villemonte_weir_flow(h1: float, h2: float, crest: float, b_weir: float) -> float:
    """Smoothly regularized Villemonte submerged weir discharge (`h1 >= h2`), exact for `h1 - h2 >= 0.2 mm`."""
    head1 = h1 - crest
    if head1 <= 1e-9:
        return 0.0
    q_free = 1.70 * b_weir * (head1**1.5)
    head2 = h2 - crest
    if head2 <= 0.0:
        return q_free
    dh = h1 - h2
    if dh <= 0.0:
        return 0.0
    eps_dh = 2.0e-4
    if dh < eps_dh and head1 > eps_dh:
        h2_ref = h1 - eps_dh
        sr_ref = min(0.999999, max(0.0, (h2_ref - crest) / head1))
        q_ref = q_free * ((1.0 - (sr_ref**1.5)) ** 0.385)
        return q_ref * (dh / eps_dh)
    sub_ratio = min(0.999999, max(0.0, head2 / head1))
    return q_free * ((1.0 - (sub_ratio**1.5)) ** 0.385)


def _bidirectional_weir_flow(
    h_up: float,
    h_down: float,
    crest: float,
    b_weir: float,
    *,
    flap_gate: bool = False,
) -> float:
    """Compute signed discharge (+forward downstream, -reverse tidal/backwater inflow) across a weir."""
    if h_up >= h_down:
        return _forward_villemonte_weir_flow(h_up, h_down, crest, b_weir)
    if flap_gate:
        return 0.0
    return -_forward_villemonte_weir_flow(h_down, h_up, crest, b_weir)


def _solve_tridiagonal(
    lower: Sequence[float],
    diag: Sequence[float],
    upper: Sequence[float],
    rhs: Sequence[float],
) -> list[float]:
    """Solve tridiagonal linear system `A x = rhs` via Thomas elimination."""
    n = len(diag)
    if n == 0:
        return []
    c_p = [0.0] * n
    d_p = [0.0] * n
    b0 = diag[0] if abs(diag[0]) > 1e-15 else 1.0
    c_p[0] = (upper[0] / b0) if n > 1 else 0.0
    d_p[0] = rhs[0] / b0
    for i in range(1, n):
        denom = diag[i] - lower[i] * c_p[i - 1]
        if abs(denom) <= 1e-15:
            denom = 1e-15
        c_p[i] = (upper[i] / denom) if i < n - 1 else 0.0
        d_p[i] = (rhs[i] - lower[i] * d_p[i - 1]) / denom
    x = [0.0] * n
    x[n - 1] = d_p[n - 1]
    for i in range(n - 2, -1, -1):
        x[i] = d_p[i] - c_p[i] * x[i + 1]
    return x


def _build_storm_step_durations(duration_min: float, dt_min: float) -> list[float]:
    """Partition `duration_min` into full `dt_min` steps plus any exact tail remainder step (`> 0`),
    ensuring `sum(step_dts) == duration_min` and `max(step_dts) <= 0.5 * duration_min` (`>= 2` steps).
    """
    if not math.isfinite(duration_min) or duration_min <= 0.0:
        raise ValueError(f"storm_duration_min must be finite and positive, got {duration_min}")
    if not math.isfinite(dt_min) or dt_min <= 0.0:
        raise ValueError(f"time_step_min must be finite and positive, got {dt_min}")
    n_full = int(math.floor(duration_min / dt_min + 1e-9))
    rem_min = duration_min - n_full * dt_min
    step_dts: list[float] = [dt_min] * n_full
    if rem_min > 1e-7:
        step_dts.append(rem_min)
    if len(step_dts) < 2:
        return [0.5 * duration_min, 0.5 * duration_min]
    if step_dts[0] > 0.5 * duration_min + 1e-9:
        half0 = 0.5 * step_dts[0]
        step_dts = [half0, half0, *step_dts[1:]]
    return step_dts


def _synthesize_physical_storm_hydrograph(
    q_base: float,
    q_peak: float,
    dt_min: float,
    duration_min: float = 60.0,
    *,
    step_durations_min: Sequence[float] | None = None,
) -> list[float]:
    """Synthesize a physical-time storm hydrograph over `duration_min` whose total inflow volume
    `sum(q_k * dt_k * 60)` is invariant across ALL `time_step_min` (divisor AND non-divisor!),
    while preserving `inflow[0] == q_base` and `max(inflow) == q_peak`.
    """
    step_dts = (
        [float(x) for x in step_durations_min]
        if step_durations_min is not None
        else _build_storm_step_durations(duration_min, dt_min)
    )
    total_dur = sum(step_dts)
    n_steps = len(step_dts)
    t_starts: list[float] = []
    acc_t = 0.0
    for d_k in step_dts:
        t_starts.append(acc_t)
        acc_t += d_k

    # Select peak index near 0.25 * duration_min among steps with step_dts[k] <= 0.5 * total_dur
    target_t_peak = 0.25 * total_dur
    valid_peaks = [k for k in range(1, n_steps) if step_dts[k] <= 0.5 * total_dur + 1e-9]
    if not valid_peaks:
        valid_peaks = [1]
    k_peak = min(valid_peaks, key=lambda k: abs(t_starts[k] - target_t_peak))
    t_peak = max(1e-9, t_starts[k_peak])
    recess_span = max(1e-9, total_dur - t_peak)

    weights: list[float] = []
    for k in range(n_steps):
        if k == 0:
            weights.append(0.0)
        elif k == k_peak:
            weights.append(1.0)
        elif k < k_peak:
            weights.append(max(0.0, min(1.0, t_starts[k] / t_peak)))
        else:
            weights.append(max(0.0, min(1.0, (total_dur - t_starts[k]) / recess_span)))

    # Enforce exact storm-excess integral `sum(w_k * dt_k) == 0.5 * total_dur` with `w_k in [0, 1]`.
    target_excess_min = 0.5 * total_dur
    rem_target = target_excess_min - step_dts[k_peak]
    free_indices = [k for k in range(1, n_steps) if k != k_peak]
    if free_indices and rem_target >= 0.0:
        active = set(free_indices)
        rem_left = rem_target
        for _ in range(len(free_indices) + 1):
            cur_sum = sum(weights[k] * step_dts[k] for k in active)
            if cur_sum <= 1e-12:
                avail_dt = sum(step_dts[k] for k in active)
                fill_w = min(1.0, rem_left / max(avail_dt, 1e-12))
                for k in active:
                    weights[k] = fill_w
                break
            scale = rem_left / cur_sum
            saturated = [k for k in active if weights[k] * scale > 1.0 + 1e-12]
            if not saturated:
                for k in active:
                    weights[k] = max(0.0, min(1.0, weights[k] * scale))
                break
            for k in saturated:
                weights[k] = 1.0
                rem_left = max(0.0, rem_left - step_dts[k])
                active.remove(k)
            if not active:
                break

    return [q_base + w * (q_peak - q_base) for w in weights]


def simulate_wwtp_dynamic_storm_routing(
    spec: Mapping[str, Any],
    *,
    flap_gate: bool | None = None,
    min_required_freeboard_m: float | None = None,
    strict_freeboard: bool | None = None,
) -> dict[str, Any]:
    """Run coupled level-pool / bidirectional weir-submergence dynamic storm & tidal routing across basins.

    Solves `A_i * dh_i/dt = Q_in,i(h, t) - Q_out,i(h_i, h_{i+1})` using L-stable 2nd-order TR-BDF2 with
    real-time `dQ/dh` CFL-adaptive sub-stepping, supporting reverse tidal backflow, optional flap-gate
    check valves (`flap_gate`), and GB 50014 minimum freeboard warnings (`min_required_freeboard_m`, default 0.30 m).
    """
    ground_m, flood_m, elevation_datum, _, _ = _resolve_wwtp_datum_and_defaults(spec)
    dt_min = float(spec.get("time_step_min", 5.0))
    if not math.isfinite(dt_min) or dt_min <= 0.0:
        raise ValueError(f"time_step_min must be finite and positive, got {dt_min}")
    dt_s = dt_min * 60.0
    storm_duration_min = float(spec.get("storm_duration_min", 60.0))
    if not math.isfinite(storm_duration_min) or storm_duration_min <= 0.0:
        raise ValueError(f"storm_duration_min must be finite and positive, got {storm_duration_min}")

    raw_inflow = spec.get("inflow_m3_s")
    if isinstance(raw_inflow, Sequence) and not isinstance(raw_inflow, (str, bytes)) and len(raw_inflow) > 0:
        inflow_series = [float(q) for q in raw_inflow]
        if "storm_duration_min" in spec and spec["storm_duration_min"] is not None:
            prev_dur = max(0, len(inflow_series) - 1) * dt_min
            if prev_dur < storm_duration_min < len(inflow_series) * dt_min - 1e-7:
                step_dt_mins = [dt_min] * (len(inflow_series) - 1) + [storm_duration_min - prev_dur]
            else:
                step_dt_mins = [dt_min] * len(inflow_series)
        else:
            step_dt_mins = [dt_min] * len(inflow_series)
    elif any(k in spec and spec[k] is not None for k in ("design_flow_m3_d", "capacity_m3_d", "storm_peak_factor")):
        design_flow_m3_d = float(spec.get("design_flow_m3_d", spec.get("capacity_m3_d", 25000.0)))
        storm_peak_factor = float(spec.get("storm_peak_factor", 2.6))
        if (
            not math.isfinite(design_flow_m3_d)
            or not math.isfinite(storm_peak_factor)
            or design_flow_m3_d <= 0.0
            or storm_peak_factor <= 0.0
        ):
            raise ValueError(
                f"design_flow_m3_d ({design_flow_m3_d}) and storm_peak_factor ({storm_peak_factor}) must be finite and positive"
            )
        q_avg = design_flow_m3_d / 86400.0
        q_peak = q_avg * storm_peak_factor
        step_dt_mins = _build_storm_step_durations(storm_duration_min, dt_min)
        inflow_series = _synthesize_physical_storm_hydrograph(
            q_avg,
            q_peak,
            dt_min,
            storm_duration_min,
            step_durations_min=step_dt_mins,
        )
    else:
        step_dt_mins = _build_storm_step_durations(storm_duration_min, dt_min)
        inflow_series = _synthesize_physical_storm_hydrograph(
            0.30,
            1.05,
            dt_min,
            storm_duration_min,
            step_durations_min=step_dt_mins,
        )

    if not inflow_series:
        raise ValueError("inflow_m3_s must contain at least one time step")
    for idx_q, q_val in enumerate(inflow_series):
        if not math.isfinite(q_val) or q_val < 0.0:
            raise ValueError(f"inflow_m3_s[{idx_q}] must be finite and non-negative, got {q_val}")
    n_steps = len(inflow_series)

    step_t_starts_min: list[float] = []
    acc_dur_min = 0.0
    for dt_k_min in step_dt_mins:
        step_t_starts_min.append(acc_dur_min)
        acc_dur_min += dt_k_min
    total_dur_min = acc_dur_min

    use_continuous_tide = False
    _eval_tide_fn = lambda _t_m: flood_m  # noqa: E731

    tide_raw = spec.get("receiving_stage_m")
    if isinstance(tide_raw, Sequence) and not isinstance(tide_raw, (str, bytes)) and len(tide_raw) > 0:
        raw_tide_vals = [float(v) for v in tide_raw]
        for idx_t, t_val in enumerate(raw_tide_vals):
            if not math.isfinite(t_val):
                raise ValueError(f"receiving_stage_m[{idx_t}] must be finite, got {t_val}")
        if len(raw_tide_vals) == n_steps or len(raw_tide_vals) == 1:
            tide_series = list(raw_tide_vals) if len(raw_tide_vals) == n_steps else [raw_tide_vals[0]] * n_steps
        else:
            use_continuous_tide = True

            def _interp_tide_series(t_m: float, _vals: Sequence[float] = tuple(raw_tide_vals)) -> float:
                if total_dur_min <= 1e-9 or len(_vals) <= 1:
                    return _vals[-1]
                u_pos = max(0.0, min(1.0, t_m / total_dur_min)) * float(len(_vals) - 1)
                k0 = min(len(_vals) - 1, int(math.floor(u_pos)))
                k1 = min(len(_vals) - 1, k0 + 1)
                frac = u_pos - float(k0)
                return _vals[k0] + frac * (_vals[k1] - _vals[k0])

            _eval_tide_fn = _interp_tide_series
            tide_series = [_eval_tide_fn(ts_m) for ts_m in step_t_starts_min]
    elif tide_raw is not None and not isinstance(tide_raw, Sequence):
        const_tide = float(tide_raw)
        if not math.isfinite(const_tide):
            raise ValueError(f"receiving_stage_m must be finite, got {const_tide}")
        tide_series = [const_tide] * n_steps
    elif any(k in spec and spec[k] is not None for k in ("receiving_high_tide_m", "normal_tailwater_m")):
        h_norm = (
            float(spec["normal_tailwater_m"])
            if ("normal_tailwater_m" in spec and spec["normal_tailwater_m"] is not None)
            else flood_m
        )
        h_high = (
            float(spec["receiving_high_tide_m"])
            if ("receiving_high_tide_m" in spec and spec["receiving_high_tide_m"] is not None)
            else h_norm
        )
        if not (math.isfinite(h_norm) and math.isfinite(h_high)):
            raise ValueError("normal_tailwater_m and receiving_high_tide_m must be finite")
        if n_steps <= 1:
            tide_series = [h_high]
        else:
            use_continuous_tide = True

            def _synth_physical_tide(t_m: float, _hn: float = h_norm, _hh: float = h_high) -> float:
                if total_dur_min <= 1e-9:
                    return _hh
                tc = max(0.0, min(total_dur_min, t_m))
                t_pk = 0.60 * total_dur_min
                if tc <= t_pk:
                    w_t = 0.5 * (1.0 - math.cos(math.pi * tc / max(t_pk, 1e-9)))
                else:
                    rem_t = max(total_dur_min - t_pk, 1e-9)
                    w_t = 0.35 + 0.65 * (0.5 * (1.0 + math.cos(math.pi * (tc - t_pk) / rem_t)))
                return _hn + w_t * (_hh - _hn)

            _eval_tide_fn = _synth_physical_tide
            tide_series = [_eval_tide_fn(ts_m) for ts_m in step_t_starts_min]
    else:
        tide_series = [flood_m] * n_steps

    for idx_t, t_val in enumerate(tide_series):
        if not math.isfinite(t_val):
            raise ValueError(f"receiving_stage_m[{idx_t}] must be finite, got {t_val}")

    default_flap = bool(_parse_optional_bool(spec.get("flap_gate"), field_name="flap_gate")) if flap_gate is None else bool(flap_gate)
    strict_fb = bool(_parse_optional_bool(spec.get("strict_freeboard"), field_name="strict_freeboard")) if strict_freeboard is None else bool(strict_freeboard)
    req_freeboard = (
        float(spec.get("min_required_freeboard_m", 0.30))
        if min_required_freeboard_m is None
        else float(min_required_freeboard_m)
    )
    if not math.isfinite(req_freeboard) or req_freeboard < 0.0:
        raise ValueError(f"min_required_freeboard_m must be finite and non-negative, got {req_freeboard}")

    default_storm_basins = (
        {"id": "U02", "name": "旋流沉砂池", "area_m2": 120.0, "weir_crest_m": 4.20, "top_wall_m": 5.05, "weir_width_m": 3.2},
        {"id": "U03", "name": "AAO生物池", "area_m2": 1450.0, "weir_crest_m": 3.65, "top_wall_m": 4.45, "weir_width_m": 6.5},
        {"id": "U04", "name": "二沉池", "area_m2": 920.0, "weir_crest_m": 2.95, "top_wall_m": 3.65, "weir_width_m": 8.0},
        {"id": "U06", "name": "紫外消毒渠", "area_m2": 160.0, "weir_crest_m": 1.75, "top_wall_m": 2.45, "weir_width_m": 3.0},
    )
    if "basins" in spec and spec["basins"] is not None:
        raw_basins = [dict(b) for b in spec["basins"]]
    else:
        raw_basins = [
            {
                **b,
                "weir_crest_m": round(float(b["weir_crest_m"]) + ground_m, 4),
                "top_wall_m": round(float(b["top_wall_m"]) + ground_m, 4),
            }
            for b in default_storm_basins
        ]
    if not raw_basins:
        raise ValueError("basins must contain at least one treatment basin")

    n_b = len(raw_basins)
    areas: list[float] = []
    crests: list[float] = []
    top_walls: list[float] = []
    b_weirs: list[float] = []
    levels: list[float] = []
    for i, b in enumerate(raw_basins):
        a_i = float(b["area_m2"])
        c_i = float(b["weir_crest_m"])
        tw_i = float(b["top_wall_m"])
        bw_i = float(b.get("weir_width_m", 3.5))
        lv_i = float(b.get("initial_level_m", c_i + 0.12))
        if not all(math.isfinite(x) for x in (a_i, c_i, tw_i, bw_i, lv_i)) or a_i <= 0.0 or bw_i <= 0.0:
            raise ValueError(f"invalid non-finite or non-positive basin parameters at index {i}")
        if tw_i <= c_i:
            raise ValueError(
                f"basin {b.get('id', i)!r} top_wall_m ({tw_i}) must be strictly above weir_crest_m ({c_i})"
            )
        areas.append(max(0.25, a_i))
        crests.append(c_i)
        top_walls.append(tw_i)
        b_weirs.append(max(0.1, bw_i))
        levels.append(lv_i)

    basin_flaps = [
        bool(_parse_optional_bool(b["flap_gate"], field_name="flap_gate"))
        if "flap_gate" in b and b["flap_gate"] is not None
        else (default_flap if i == n_b - 1 else False)
        for i, b in enumerate(raw_basins)
    ]
    peak_levels = list(levels)
    overflow_vols = [0.0] * n_b
    backflow_vols = [0.0] * n_b
    peak_backflows = [0.0] * n_b
    step_level_history: list[list[float]] = [[] for _ in range(n_b)]
    first_overflow: dict[str, Any] | None = None
    total_sub_steps = 0

    def _weir_flows(h_vec: Sequence[float], h_tail_val: float) -> list[float]:
        qs: list[float] = []
        for idx_b in range(n_b):
            hd = h_vec[idx_b + 1] if idx_b + 1 < n_b else h_tail_val
            qs.append(
                _bidirectional_weir_flow(
                    h_vec[idx_b],
                    hd,
                    crests[idx_b],
                    b_weirs[idx_b],
                    flap_gate=basin_flaps[idx_b],
                )
            )
        return qs

    def _rhs_rates(h_vec: Sequence[float], q_in_val: float, h_tail_val: float) -> tuple[list[float], list[float]]:
        qs = _weir_flows(h_vec, h_tail_val)
        rates = [0.0] * n_b
        for idx_b in range(n_b):
            q_up_i = q_in_val if idx_b == 0 else qs[idx_b - 1]
            rates[idx_b] = (q_up_i - qs[idx_b]) / areas[idx_b]
        return rates, qs

    def _max_jacobian_rate(h_vec: Sequence[float], h_tail_val: float) -> float:
        eps = 1.0e-5
        max_lam = 0.0
        for idx_b in range(n_b):
            hd = h_vec[idx_b + 1] if idx_b + 1 < n_b else h_tail_val
            q0 = _bidirectional_weir_flow(h_vec[idx_b], hd, crests[idx_b], b_weirs[idx_b], flap_gate=basin_flaps[idx_b])
            qp = _bidirectional_weir_flow(h_vec[idx_b] + eps, hd, crests[idx_b], b_weirs[idx_b], flap_gate=basin_flaps[idx_b])
            dq_dhu = abs(qp - q0) / eps
            max_lam = max(max_lam, dq_dhu / areas[idx_b])
            if idx_b + 1 < n_b:
                q_dn = _bidirectional_weir_flow(h_vec[idx_b], hd + eps, crests[idx_b], b_weirs[idx_b], flap_gate=basin_flaps[idx_b])
                dq_dhd = abs(q_dn - q0) / eps
                max_lam = max(max_lam, dq_dhd / areas[idx_b + 1], (dq_dhu + dq_dhd) / min(areas[idx_b], areas[idx_b + 1]))
        return max_lam

    def _solve_implicit(h_rhs_anchor: Sequence[float], alpha_dt: float, q_in_val: float, h_tail_val: float) -> list[float]:
        """Solve `h - h_rhs_anchor - alpha_dt * f(h) = 0` via damped tridiagonal Newton-Raphson."""
        h_cur = list(h_rhs_anchor)
        eps_fd = 1.0e-6
        for _ in range(18):
            f_rates, qs_cur = _rhs_rates(h_cur, q_in_val, h_tail_val)
            res = [h_cur[i] - h_rhs_anchor[i] - alpha_dt * f_rates[i] for i in range(n_b)]
            res_norm = max(abs(r) for r in res)
            if res_norm <= 1e-9:
                break

            dq_du = [0.0] * n_b
            dq_dd = [0.0] * n_b
            for i in range(n_b):
                hd = h_cur[i + 1] if i + 1 < n_b else h_tail_val
                qu_p = _bidirectional_weir_flow(h_cur[i] + eps_fd, hd, crests[i], b_weirs[i], flap_gate=basin_flaps[i])
                dq_du[i] = max(0.0, (qu_p - qs_cur[i]) / eps_fd)
                if i + 1 < n_b:
                    qd_p = _bidirectional_weir_flow(h_cur[i], hd + eps_fd, crests[i], b_weirs[i], flap_gate=basin_flaps[i])
                    dq_dd[i] = min(0.0, (qd_p - qs_cur[i]) / eps_fd)

            lower = [0.0] * n_b
            diag = [1.0] * n_b
            upper = [0.0] * n_b
            for i in range(n_b):
                c_i = alpha_dt / areas[i]
                diag[i] = 1.0 + c_i * (dq_du[i] - (dq_dd[i - 1] if i > 0 else 0.0))
                if i > 0:
                    lower[i] = -c_i * dq_du[i - 1]
                if i + 1 < n_b:
                    upper[i] = c_i * dq_dd[i]

            neg_res = [-r for r in res]
            delta = _solve_tridiagonal(lower, diag, upper, neg_res)
            step_max = max(abs(d) for d in delta)
            lam = 1.0
            accepted = False
            for _ in range(8):
                h_try = [h_cur[i] + lam * delta[i] for i in range(n_b)]
                f_try, _ = _rhs_rates(h_try, q_in_val, h_tail_val)
                res_try = max(abs(h_try[i] - h_rhs_anchor[i] - alpha_dt * f_try[i]) for i in range(n_b))
                if res_try < res_norm or res_try <= 1e-9:
                    h_cur = h_try
                    accepted = True
                    break
                lam *= 0.5
            if not accepted:
                h_cur = [h_cur[i] + lam * delta[i] for i in range(n_b)]
            if step_max * lam <= 1e-9:
                break
        return h_cur

    gamma = 2.0 - math.sqrt(2.0)  # TR-BDF2 L-stable stage ratio (~0.585786)
    w_bdf0 = ((1.0 - gamma) ** 2) / (gamma * (2.0 - gamma))
    w_bdf1 = 1.0 / (gamma * (2.0 - gamma))
    w_bdfa = (1.0 - gamma) / (2.0 - gamma)
    min_sub_dt = max(0.05, dt_s / 2400.0)

    elapsed_before_s = 0.0
    peak_tide_seen = max(tide_series)
    for step_k in range(n_steps):
        q_plant_in = inflow_series[step_k]
        h_tail_step = tide_series[step_k]
        step_dt_s = step_dt_mins[step_k] * 60.0
        t_in_step = 0.0

        while t_in_step < step_dt_s - 1e-9:
            t_rem = step_dt_s - t_in_step
            h_tail_0 = _eval_tide_fn((elapsed_before_s + t_in_step) / 60.0) if use_continuous_tide else h_tail_step
            f_n, qs_n = _rhs_rates(levels, q_plant_in, h_tail_0)
            lam_max = _max_jacobian_rate(levels, h_tail_0)
            v_max = max((abs(v) for v in f_n), default=0.0)
            cfl_dt = 0.80 / max(lam_max, 1e-6)
            dh_dt = 0.025 / max(v_max, 1e-6)
            sub_dt = min(t_rem, 15.0, max(min_sub_dt, min(cfl_dt, dh_dt)))
            if t_rem - sub_dt < 0.25 * min_sub_dt:
                sub_dt = t_rem

            if use_continuous_tide:
                h_tail_1 = _eval_tide_fn((elapsed_before_s + t_in_step + gamma * sub_dt) / 60.0)
                h_tail_2 = _eval_tide_fn((elapsed_before_s + t_in_step + sub_dt) / 60.0)
                peak_tide_seen = max(peak_tide_seen, h_tail_0, h_tail_1, h_tail_2)
            else:
                h_tail_1 = h_tail_step
                h_tail_2 = h_tail_step

            # Stage 1 (Trapezoidal to t + gamma * sub_dt)
            anchor_1 = [levels[i] + 0.5 * gamma * sub_dt * f_n[i] for i in range(n_b)]
            h_stage1 = _solve_implicit(anchor_1, 0.5 * gamma * sub_dt, q_plant_in, h_tail_1)

            # Stage 2 (BDF2 to t + sub_dt, L-stable damping of stiff modes)
            anchor_2 = [w_bdf1 * h_stage1[i] - w_bdf0 * levels[i] for i in range(n_b)]
            h_next = _solve_implicit(anchor_2, w_bdfa * sub_dt, q_plant_in, h_tail_2)

            qs_mid = _weir_flows(h_stage1, h_tail_1)
            qs_end = _weir_flows(h_next, h_tail_2)

            t_in_step += sub_dt
            total_sub_steps += 1
            t_elapsed_min = (elapsed_before_s + t_in_step) / 60.0

            for i in range(n_b):
                q_rep = 0.25 * qs_n[i] + 0.50 * qs_mid[i] + 0.25 * qs_end[i]
                if q_rep < -1e-9:
                    backflow_vols[i] += (-q_rep) * sub_dt
                min_q = min(qs_n[i], qs_mid[i], qs_end[i])
                if min_q < -1e-9:
                    peak_backflows[i] = max(peak_backflows[i], -min_q)

                # Record unclipped peak water surface BEFORE clamping overflowed basin water level to wall top!
                peak_levels[i] = max(peak_levels[i], h_next[i])
                if h_next[i] > top_walls[i]:
                    surcharge_m = h_next[i] - top_walls[i]
                    ov_vol = surcharge_m * areas[i]
                    overflow_vols[i] += ov_vol
                    if first_overflow is None:
                        first_overflow = {
                            "basin_id": str(raw_basins[i]["id"]),
                            "basin_name": str(raw_basins[i]["name"]),
                            "time_min": round(t_elapsed_min, 2),
                            "water_level_m": round(h_next[i], 3),
                            "top_wall_m": round(top_walls[i], 3),
                            "surcharge_depth_m": round(surcharge_m, 3),
                            "backflow_induced": bool(min_q < -1e-6),
                        }
                    h_next[i] = top_walls[i]

            levels = h_next

        elapsed_before_s += step_dt_s
        for i in range(n_b):
            step_level_history[i].append(round(levels[i], 5))

    basin_results: list[dict[str, Any]] = []
    freeboard_warnings: list[dict[str, Any]] = []
    for i, b in enumerate(raw_basins):
        top_w = top_walls[i]
        min_fb = top_w - peak_levels[i]
        is_overflowed = overflow_vols[i] > 1e-6
        fb_warn = bool(is_overflowed or min_fb < req_freeboard - 1e-6)
        if fb_warn:
            freeboard_warnings.append(
                {
                    "code": "BASIN_OVERFLOW" if is_overflowed else "FREEBOARD_BELOW_GB50014_MIN",
                    "basin_id": str(b["id"]),
                    "basin_name": str(b["name"]),
                    "min_freeboard_m": round(min_fb, 3),
                    "min_required_freeboard_m": round(req_freeboard, 3),
                }
            )
        basin_results.append(
            {
                "id": str(b["id"]),
                "name": str(b["name"]),
                "peak_water_level_m": round(peak_levels[i], 3),
                "top_wall_m": round(top_w, 3),
                "min_freeboard_m": round(min_fb, 3),
                "min_required_freeboard_m": round(req_freeboard, 3),
                "freeboard_ok": not fb_warn,
                "freeboard_warning": fb_warn,
                "flap_gate": basin_flaps[i],
                "backflow_volume_m3": round(backflow_vols[i], 2),
                "peak_backflow_m3_s": round(peak_backflows[i], 4),
                "overflow_volume_m3": round(overflow_vols[i], 2),
                "overflowed": is_overflowed,
                "level_series_m": step_level_history[i],
            }
        )

    total_backflow_vol = sum(backflow_vols)
    max_backflow_rate = max(peak_backflows, default=0.0)
    total_inflow_vol_m3 = sum(q_k * (dt_m * 60.0) for q_k, dt_m in zip(inflow_series, step_dt_mins))
    total_sim_duration_min = sum(step_dt_mins)
    has_fb_warn = len(freeboard_warnings) > 0
    if first_overflow is not None:
        top_status = "overflow_detected"
        compliance_status = "overflow_detected"
        check_status = "failed"
    elif has_fb_warn:
        top_status = "freeboard_insufficient" if strict_fb else "passed"
        compliance_status = "freeboard_insufficient"
        check_status = "warning"
    else:
        top_status = "passed"
        compliance_status = "passed"
        check_status = "passed"

    return {
        "model": "coupled_level_pool_villemonte_routing",
        "numerical_scheme": "tr_bdf2_adaptive_cfl",
        "status": top_status,
        "compliance_status": compliance_status,
        "gb50014_freeboard_status": compliance_status,
        "check_status": check_status,
        "overall_passed": bool(first_overflow is None and not has_fb_warn),
        "ground_elevation_m": ground_m,
        "elevation_datum": elevation_datum or ("相对标高" if abs(ground_m) < 1e-6 else "绝对高程"),
        "time_step_min": dt_min,
        "step_durations_min": [round(dt_m, 4) for dt_m in step_dt_mins],
        "storm_duration_min": round(total_sim_duration_min, 3),
        "total_inflow_volume_m3": round(total_inflow_vol_m3, 3),
        "sub_step_count": total_sub_steps,
        "flap_gate": default_flap,
        "min_required_freeboard_m": round(req_freeboard, 3),
        "freeboard_ok": not has_fb_warn,
        "freeboard_warning": has_fb_warn,
        "freeboard_warnings": freeboard_warnings,
        "backflow_detected": total_backflow_vol > 1e-6,
        "total_backflow_volume_m3": round(total_backflow_vol, 2),
        "peak_backflow_m3_s": round(max_backflow_rate, 4),
        "peak_inflow_m3_s": round(max(inflow_series), 3),
        "peak_receiving_stage_m": round(peak_tide_seen, 3),
        "inflow_m3_s": [round(q, 5) for q in inflow_series],
        "receiving_stage_m": [round(h, 4) for h in tide_series[:n_steps]],
        "first_overflow": first_overflow,
        "basins": basin_results,
    }


simulate_storm_detention_routing = simulate_wwtp_dynamic_storm_routing
