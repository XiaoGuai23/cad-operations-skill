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
import heapq
import json
import math
from pathlib import Path
import re
from typing import Any

import ezdxf

from cad_skill_core.drawing_effort import drawing_plan
from cad_skill_core.dxf_metadata import save_dxf
from .wwtp_drawings import _resolve_wwtp_datum_and_defaults

_SAFE_WWTP_STEM_RE = re.compile(r"^[A-Za-z0-9._\-\u4e00-\u9fff]+$")
_GRAVITY_OR_NEGATED_PRESSURE_RE = re.compile(
    r"(?:无压力|无压|非压力|非有压|自流|重力|non[\s_\-]*pressur\w*|unpressur\w*|gravity)",
    re.IGNORECASE,
)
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
        if s in {
            "false",
            "0",
            "no",
            "off",
            "n",
            "gravity",
            "non-pressurized",
            "non_pressurized",
            "unpressurized",
            "否",
            "重力",
            "重力流",
            "自流",
            "无压",
            "无压力",
            "非压力",
            "非有压",
        }:
            return False
        if s in {"true", "1", "yes", "on", "y", "pressure", "pressurized", "是", "压力", "压力流", "有压", "加压"}:
            return True
        raise ValueError(f"invalid boolean string for {field_name}: {val!r}")
    return bool(val)


def _infer_pipe_pressure_mode(p: Mapping[str, Any]) -> bool:
    """Resolve whether pipe `p` is pressurized (`pressure_pipe`), honoring explicit boolean/string flags
    first, rejecting negated/gravity labels (`无压力`/`非压力`/`重力`/`non-pressurized`/`unpressurized`),
    and inferring Chinese/English pressurized pipe naming when `pressure_pipe` is omitted.
    """
    for key in ("pressure_pipe", "is_pressure", "pressurized"):
        if key in p and p[key] is not None:
            parsed = _parse_optional_bool(p[key], field_name=key)
            if parsed is not None:
                return parsed
    flow_mode = str(p.get("flow_mode") or p.get("pipe_type") or p.get("type") or "").strip()
    if flow_mode:
        if _GRAVITY_OR_NEGATED_PRESSURE_RE.search(flow_mode):
            return False
        if _PRESSURE_PIPE_HINT_RE.search(flow_mode):
            return True
    blob = " ".join(str(p.get(k) or "") for k in ("system", "medium", "name", "description"))
    if blob.strip():
        if _GRAVITY_OR_NEGATED_PRESSURE_RE.search(blob):
            return False
        if _PRESSURE_PIPE_HINT_RE.search(blob):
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
                wide_exact_joint = ang_rad >= math.radians(75.0) and ep_dist <= 0.02
                cap_trench = 0.45 if wide_exact_joint else 0.32
                cap_wall = 0.42 if wide_exact_joint else 0.20
                if trench_collar:
                    trim_m = min(
                        2.2,
                        cap_trench * min(la, lb),
                        max(1.0, (r_sum + min_horizontal_clearance_m + ep_dist + 0.05) / denom_sin),
                    )
                else:
                    trim_m = min(
                        1.45,
                        cap_wall * min(la, lb),
                        max(0.75, (r_sum + 0.35 + ep_dist) / max(0.50, denom_sin)),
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
    raw_w = tk["w_m"] if "w_m" in tk and tk["w_m"] is not None else tk.get("width_m", tk.get("length_m"))
    raw_h = tk["h_m"] if "h_m" in tk and tk["h_m"] is not None else tk.get("height_m", tk.get("breadth_m"))
    if raw_w is None or raw_h is None:
        return None
    tw, th = float(raw_w), float(raw_h)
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


def _sanitary_quality_tier(system_group: str) -> int | None:
    """GB 50289 / GB 50336 sanitary water-quality hierarchy: potable (2) > reclaimed (1) > foul sewage/sludge (0)."""
    if system_group == "water_supply":
        return 2
    if system_group == "reclaimed_water":
        return 1
    if system_group in {"wastewater", "sludge"}:
        return 0
    return None


def _extract_shared_pipe_joints(
    pipes: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Extract original shared joints / manhole / tee connections prior to routing or LP solving.

    Records every distinct pipe pair `(pa, pb)` (`a < b`) whose endpoints either:
      - lie within planar distance `<= 10 mm` (`0.010 m`) with compatible pressure/vertical-level coordinates, or
      - share an explicit node/manhole identifier, or
      - share the same pressure tee (`<= 20 mm`) / gravity manhole chamber (`<= 250 mm`) within the same system group.
    """
    recs: list[dict[str, Any]] = []
    for idx, p in enumerate(pipes):
        pid = str(p.get("id") or p.get("pipe_id") or f"P-{idx + 1:02d}")
        x1, y1 = float(p["x1_m"]), float(p["y1_m"])
        x2, y2 = float(p["x2_m"]), float(p["y2_m"])
        z1 = float(p.get("z1_invert_m", 0.0))
        z2 = float(p.get("z2_invert_m", z1))
        hlen = math.hypot(x2 - x1, y2 - y1)
        sys_str = str(p.get("system") or p.get("medium") or "工艺管道")
        sys_grp = _classify_pipe_system(sys_str)
        is_press = _infer_pipe_pressure_mode(p)
        n1 = p.get("start_node") or p.get("from_manhole") or p.get("upstream_manhole")
        n2 = p.get("end_node") or p.get("to_manhole") or p.get("downstream_manhole")
        recs.append(
            {
                "idx": idx,
                "id": pid,
                "x1": x1,
                "y1": y1,
                "z1": z1,
                "x2": x2,
                "y2": y2,
                "z2": z2,
                "is_vertical": hlen < 1e-6,
                "pressure_pipe": is_press,
                "system_group": sys_grp,
                "tier": _sanitary_quality_tier(sys_grp),
                "node1": str(n1).strip() if n1 is not None and str(n1).strip() else None,
                "node2": str(n2).strip() if n2 is not None and str(n2).strip() else None,
            }
        )

    joints: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, int, str, int]] = set()
    n_p = len(recs)
    for a in range(n_p):
        pa = recs[a]
        pts_a = ((1, pa["x1"], pa["y1"], pa["z1"], pa["node1"]), (2, pa["x2"], pa["y2"], pa["z2"], pa["node2"]))
        for b in range(a + 1, n_p):
            pb = recs[b]
            if pa["id"] == pb["id"]:
                continue
            pts_b = ((1, pb["x1"], pb["y1"], pb["z1"], pb["node1"]), (2, pb["x2"], pb["y2"], pb["z2"], pb["node2"]))

            # Never treat two collinearly overlapping parallel runs as an end-to-end joint
            if not pa["is_vertical"] and not pb["is_vertical"]:
                ov_j = _segment_collinear_overlap_2d(
                    pa["x1"], pa["y1"], pa["x2"], pa["y2"],
                    pb["x1"], pb["y1"], pb["x2"], pb["y2"],
                )
                if ov_j is not None and ov_j["overlap_length_m"] > 0.25:
                    continue

            # If one pipe is vertical and the other horizontal, only consider the closer Z end of the vertical riser
            allowed_pairs: list[tuple[int, int, float, float]] = []
            for ep_a, ax, ay, az, na in pts_a:
                for ep_b, bx, by, bz, nb in pts_b:
                    d_xy = math.hypot(ax - bx, ay - by)
                    dz = abs(az - bz)
                    explicit_same_node = bool(na is not None and nb is not None and na == nb)
                    if not explicit_same_node:
                        if pa["pressure_pipe"] != pb["pressure_pipe"] or pa["system_group"] != pb["system_group"]:
                            continue
                        tol_xy = 0.020 if pa["pressure_pipe"] else 0.250
                        if d_xy > tol_xy:
                            continue
                        if not pa["is_vertical"] and not pb["is_vertical"] and pa["pressure_pipe"] and dz > 0.60:
                            continue
                        if (pa["is_vertical"] != pb["is_vertical"]) and dz > 0.60:
                            continue
                        if pa["is_vertical"] and pb["is_vertical"] and dz > 0.05:
                            continue
                    allowed_pairs.append((ep_a, ep_b, d_xy, dz))

            if not allowed_pairs:
                continue
            # Pick the single closest endpoint pair between two distinct segments (preventing 0-length vertical double-match)
            ep_a_best, ep_b_best, d_xy_best, _ = min(allowed_pairs, key=lambda it: (it[2], it[3]))
            jkey = (
                (pa["id"], ep_a_best, pb["id"], ep_b_best)
                if pa["id"] <= pb["id"]
                else (pb["id"], ep_b_best, pa["id"], ep_a_best)
            )
            if jkey in seen_keys:
                continue
            seen_keys.add(jkey)
            j_kind = "pressure" if (pa["pressure_pipe"] or pb["pressure_pipe"]) else "gravity_manhole"
            joints.append(
                {
                    "pipe_a": pa["id"],
                    "ep_a": ep_a_best,
                    "pipe_b": pb["id"],
                    "ep_b": ep_b_best,
                    "joint_kind": j_kind,
                    "orig_xy_gap_m": round(d_xy_best, 5),
                }
            )
    return joints


def _embedded_pipe_joints(pipes: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Read endpoint references before rerouting splits or renames a pipe."""
    joints = []
    for index, pipe in enumerate(pipes):
        entries = pipe.get("connected_joints")
        if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
            continue
        pipe_id = str(pipe.get("id") or pipe.get("pipe_id") or f"P-{index + 1:02d}")
        for entry in entries:
            if isinstance(entry, Mapping) and entry.get("peer_id"):
                joints.append({
                    "pipe_a": pipe_id, "ep_a": entry.get("self_ep", 1),
                    "pipe_b": entry["peer_id"], "ep_b": entry.get("peer_ep", 1),
                    "joint_kind": entry.get("joint_kind", "pressure"),
                    "orig_xy_gap_m": entry.get("orig_xy_gap_m", 0.0),
                })
    return joints


def _verify_shared_joint_connectivity(
    norm_pipes: Sequence[Mapping[str, Any]],
    expected_joints: Sequence[Mapping[str, Any]],
    *,
    raw_pipes: Sequence[Mapping[str, Any]] | None = None,
    joint_gap_tol_m: float = 0.005,
) -> list[dict[str, Any]]:
    """Verify every pre-solve shared joint remains connected (`<= 5 mm` gap) directly or via transition segment(s)."""
    all_joints = [*expected_joints, *_embedded_pipe_joints(raw_pipes if raw_pipes is not None else ())]
    seen_j: set[tuple[str, int, str, int]] = set()
    dedup_joints: list[dict[str, Any]] = []

    def _add_j(pa_id: str, ea: int, pb_id: str, eb: int, j_kind: str, orig_gap: float) -> None:
        if pa_id == pb_id:
            return
        k = (pa_id, ea, pb_id, eb) if pa_id <= pb_id else (pb_id, eb, pa_id, ea)
        if k in seen_j:
            return
        seen_j.add(k)
        dedup_joints.append(
            {
                "pipe_a": pa_id,
                "ep_a": ea,
                "pipe_b": pb_id,
                "ep_b": eb,
                "joint_kind": j_kind,
                "orig_xy_gap_m": orig_gap,
            }
        )

    for j in all_joints:
        _add_j(
            str(j["pipe_a"]),
            int(j["ep_a"]),
            str(j["pipe_b"]),
            int(j["ep_b"]),
            str(j.get("joint_kind", "pressure")),
            float(j.get("orig_xy_gap_m", 0.0)),
        )

    if not dedup_joints:
        return []

    n_np = len(norm_pipes)
    direct_idx: dict[str, int] = {}
    split_groups: dict[str, list[tuple[int, int]]] = {}
    is_bridge_pipe = [False] * n_np

    for idx, np_rec in enumerate(norm_pipes):
        pid = str(np_rec["id"])
        direct_idx[pid] = idx
        if "-CONN" in pid or bool(np_rec.get("is_transition_segment")) or bool(np_rec["is_vertical"]):
            is_bridge_pipe[idx] = True
        if "-S" in pid:
            base_id, tail_s = pid.rsplit("-S", 1)
            if tail_s.isdigit():
                split_groups.setdefault(base_id, []).append((int(tail_s), idx))

    for base_id in split_groups:
        split_groups[base_id].sort(key=lambda it: it[0])

    def _resolve_endpoint_node(pipe_id: str, ep: int) -> tuple[int, int] | None:
        if pipe_id in direct_idx:
            return direct_idx[pipe_id], ep
        segs = split_groups.get(pipe_id)
        if segs:
            return (segs[0][1], 1) if ep == 1 else (segs[-1][1], 2)
        return None

    def _ep_coords(p_i: int, ep: int) -> tuple[float, float, float]:
        pr = norm_pipes[p_i]
        if ep == 1:
            return float(pr["x1_m"]), float(pr["y1_m"]), float(pr["z1_invert_m"])
        return float(pr["x2_m"]), float(pr["y2_m"]), float(pr["z2_invert_m"])

    # Precompute strict `<= 5 mm` endpoint contacts across all pipes in `norm_pipes`
    n_ep_nodes = 2 * n_np
    contact_adj_press: list[list[int]] = [[] for _ in range(n_ep_nodes)]
    contact_adj_grav: list[list[int]] = [[] for _ in range(n_ep_nodes)]

    for i in range(n_np):
        pi = norm_pipes[i]
        for ep_i in (1, 2):
            ui = 2 * i + (ep_i - 1)
            xi, yi, zi = _ep_coords(i, ep_i)
            for j in range(i + 1, n_np):
                pj = norm_pipes[j]
                for ep_j in (1, 2):
                    uj = 2 * j + (ep_j - 1)
                    xj, yj, zj = _ep_coords(j, ep_j)
                    d_xy = math.hypot(xi - xj, yi - yj)
                    if d_xy > 0.255:
                        continue
                    dz = abs(zi - zj)
                    d_3d = math.sqrt(d_xy * d_xy + dz * dz)
                    if d_xy <= joint_gap_tol_m and d_3d <= joint_gap_tol_m:
                        contact_adj_press[ui].append(uj)
                        contact_adj_press[uj].append(ui)
                        contact_adj_grav[ui].append(uj)
                        contact_adj_grav[uj].append(ui)
                    elif (
                        not pi["pressure_pipe"]
                        and not pj["pressure_pipe"]
                        and pi["system_group"] == pj["system_group"]
                        and pi["start_mh"] is not None
                    ):
                        mh_i = pi["start_mh"] if ep_i == 1 else pi["end_mh"]
                        mh_j = pj["start_mh"] if ep_j == 1 else pj["end_mh"]
                        if mh_i is not None and mh_i == mh_j and d_xy <= 0.250 + joint_gap_tol_m:
                            contact_adj_grav[ui].append(uj)
                            contact_adj_grav[uj].append(ui)

    joint_issues: list[dict[str, Any]] = []
    for jrec in dedup_joints:
        pa_id = jrec["pipe_a"]
        ea = jrec["ep_a"]
        pb_id = jrec["pipe_b"]
        eb = jrec["ep_b"]
        j_kind = jrec["joint_kind"]
        orig_gap = jrec["orig_xy_gap_m"]

        na = _resolve_endpoint_node(pa_id, ea)
        nb = _resolve_endpoint_node(pb_id, eb)
        if na is None or nb is None:
            joint_issues.append(
                {
                    "code": "DISCONNECTED_PIPE_JOINT",
                    "pipes": [pa_id, pb_id],
                    # The missing endpoint has no measurable gap. Keep the audit valid JSON.
                    "planar_gap_m": None,
                    "gap_3d_m": None,
                    "max_allowed_gap_m": joint_gap_tol_m,
                    "message_zh": f"管网节点拓扑丢失：原始相连管段 {pa_id} 或 {pb_id} 在求解结果中缺失！",
                }
            )
            continue

        ia, epa_r = na
        ib, epb_r = nb
        ax, ay, az = _ep_coords(ia, epa_r)
        bx, by, bz = _ep_coords(ib, epb_r)
        gap_xy = math.hypot(ax - bx, ay - by)
        gap_3d = math.sqrt((ax - bx) ** 2 + (ay - by) ** 2 + (az - bz) ** 2)

        # 1) Direct joint check
        if j_kind == "pressure":
            direct_ok = gap_xy <= joint_gap_tol_m and gap_3d <= joint_gap_tol_m
        else:
            allowed_xy = max(joint_gap_tol_m, orig_gap + joint_gap_tol_m)
            direct_ok = gap_xy <= allowed_xy and abs(az - bz) <= 3.5

        if direct_ok:
            continue

        # 2) Transition segment / vertical riser bridge check (`<= 5 mm` at every intermediate joint!)
        start_u = 2 * ia + (epa_r - 1)
        goal_u = 2 * ib + (epb_r - 1)
        c_adj = contact_adj_press if j_kind == "pressure" else contact_adj_grav
        vis = {start_u}
        q = [start_u]
        bridged_ok = False
        hd = 0
        while hd < len(q):
            cur = q[hd]
            hd += 1
            if cur == goal_u:
                bridged_ok = True
                break
            # Traverse `<= 5 mm` endpoint contacts
            for nxt in c_adj[cur]:
                if nxt not in vis:
                    vis.add(nxt)
                    q.append(nxt)
            # Traverse across a bridging transition pipe / riser barrel (never across unrelated main trunks)
            cur_p = cur // 2
            if cur != start_u and (
                is_bridge_pipe[cur_p]
                or str(norm_pipes[cur_p]["id"]).startswith((f"{pa_id}-", f"{pb_id}-"))
            ):
                other_end = (2 * cur_p + 1) if (cur % 2 == 0) else (2 * cur_p)
                if other_end not in vis:
                    vis.add(other_end)
                    q.append(other_end)

        if not bridged_ok:
            joint_issues.append(
                {
                    "code": "DISCONNECTED_PIPE_JOINT",
                    "pipes": [pa_id, pb_id],
                    "x_m": round(0.5 * (ax + bx), 3),
                    "y_m": round(0.5 * (ay + by), 3),
                    "planar_gap_m": round(gap_xy, 4),
                    "gap_3d_m": round(gap_3d, 4),
                    "max_allowed_gap_m": joint_gap_tol_m,
                    "message_zh": (
                        f"管网节点拓扑撕裂：{pa_id} 与 {pb_id} 原始共享节点断裂 "
                        f"(平面间隙 {gap_xy:.3f}m, 三维间隙 {gap_3d:.3f}m > 5mm) 且无过渡连接短管桥接！"
                    ),
                }
            )
    return joint_issues


def audit_yard_piping_clashes(
    pipes: Sequence[Mapping[str, Any]],
    *,
    tanks: Sequence[Mapping[str, Any]] | None = None,
    min_vertical_clearance_m: float = 0.15,
    min_horizontal_clearance_m: float = 0.50,
    min_gravity_slope_permille: float = 1.0,
    ground_elevation_m: float | None = None,
    min_cover_depth_m: float | None = None,
    original_pipes: Sequence[Mapping[str, Any]] | None = None,
    expected_joints: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Check 2D plan crossings, collinear overlaps, 3D skew proximity, tank intrusions, and joint conservation (GB 50014)."""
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
        t1 = _sanitary_quality_tier(str(p1.get("system_group", "")))
        t2 = _sanitary_quality_tier(str(p2.get("system_group", "")))
        if t1 is None or t2 is None or t1 == t2:
            return None
        if t1 > t2:
            p_wat, z_wat_bot = p1, z1_bot
            p_foul, z_foul_top = p2, z2_top
        else:
            p_wat, z_wat_bot = p2, z2_bot
            p_foul, z_foul_top = p1, z1_top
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
                    f"违反 GB 50289 / GB 50336 / GB 50014：高水质管线 {p_wat['id']} 位于低水质管线 {p_foul['id']} 下方布置"
                    f"（高水质管外壁底 {z_wat_bot:+.3f}m < 低水质管外壁顶 {z_foul_top:+.3f}m），存在渗漏交叉污染风险！"
                ),
            }
        return None

    norm_pipes: list[dict[str, Any]] = []
    for idx, p in enumerate(pipes):
        pid = str(p.get("id") or p.get("pipe_id") or f"P-{idx + 1:02d}")
        dn_mm = float(p.get("dn_mm", 500.0))
        required = ("x1_m", "y1_m", "z1_invert_m", "x2_m", "y2_m", "z2_invert_m")
        missing = [key for key in required if p.get(key) is None]
        if missing:
            raise ValueError(f"管段 {pid} 缺少坐标或管底标高（米） {', '.join(missing)}")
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
        system_str = str(p.get("system") or p.get("medium") or "工艺管道")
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
        if min_cover_depth_m is not None and float(min_cover_depth_m) > 0.0 and not is_vertical:
            eff_g = 0.0 if ground_elevation_m is None else float(ground_elevation_m)
            max_crown = max(z1, z2) + dn_m + wall_t_m
            cover_m = eff_g - max_crown
            if cover_m < float(min_cover_depth_m) - 1e-6:
                issues.append(
                    {
                        "code": "PIPE_COVER_DEPTH_INSUFFICIENT",
                        "pipe_id": pid,
                        "cover_depth_m": round(cover_m, 3),
                        "required_cover_m": round(float(min_cover_depth_m), 3),
                        "ground_elevation_m": round(eff_g, 3),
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
                    if hc_vv >= min_horizontal_clearance_m - 1e-6:
                        continue
                    # As in the LP, vertical separation alone cannot certify sanitary
                    # ordering of two adjacent risers. Use their full signed Z spans.
                    gb_vv_iss = _check_potable_below_sewer(
                        pa, pb,
                        z1_bot=zva0, z1_top=zva1, z2_bot=zvb0, z2_top=zvb1,
                        xm=0.5 * (pa["x1_m"] + pb["x1_m"]),
                        ym=0.5 * (pa["y1_m"] + pb["y1_m"]),
                        clear_v_val=vc_vv, kind_lbl="vertical_riser_proximity",
                    )
                    clearance_ok = vc_vv >= min_vertical_clearance_m - 1e-6
                    if clearance_ok and gb_vv_iss is None:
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
                    if not clearance_ok:
                        issues.append({"code": v_code, **{k: v for k, v in rec_vv.items() if k != "ok"}})
                    if gb_vv_iss is not None:
                        issues.append(gb_vv_iss)
                    continue

                pv, ph = (pa, pb) if pa["is_vertical"] else (pb, pa)
                xv, yv = pv["x1_m"], pv["y1_m"]
                zv_bot = min(pv["z1_invert_m"], pv["z2_invert_m"])
                zv_top = max(pv["z1_invert_m"], pv["z2_invert_m"])
                lh = math.hypot(ph["x2_m"] - ph["x1_m"], ph["y2_m"] - ph["y1_m"])
                dxh, dyh = ph["x2_m"] - ph["x1_m"], ph["y2_m"] - ph["y1_m"]
                t_proj_raw = ((xv - ph["x1_m"]) * dxh + (yv - ph["y1_m"]) * dyh) / max(lh * lh, 1e-12)
                th0, th1 = 0.0, 1.0
                same_press_mode = (
                    bool(ph.get("pressure_pipe", False)) == bool(pv.get("pressure_pipe", False))
                    and ph.get("system_group") == pv.get("system_group")
                )
                trim_v = min(1.2, 0.28 * lh, max(0.85, od_sum_half + min_horizontal_clearance_m + 0.05))
                end_z_tol = max(0.25, 0.65 * od_sum_half)
                # ONLY trim at genuine top/bottom drop-manhole nozzles moving outward from `(xv, yv)` —
                # NEVER trim mid-barrel horizontal pipes piercing through the riser shaft!
                if (
                    same_press_mode
                    and ph["start_mh"] is not None
                    and ph["start_mh"] == pv["start_mh"]
                    and math.hypot(ph["x1_m"] - xv, ph["y1_m"] - yv) <= 0.15
                    and min(abs(ph["z1_invert_m"] - zv_top), abs(ph["z1_invert_m"] - zv_bot)) <= end_z_tol
                    and t_proj_raw <= 1e-4
                ):
                    th0 = max(th0, trim_v / lh)
                if (
                    same_press_mode
                    and ph["end_mh"] is not None
                    and ph["end_mh"] == pv["start_mh"]
                    and math.hypot(ph["x2_m"] - xv, ph["y2_m"] - yv) <= 0.15
                    and min(abs(ph["z2_invert_m"] - zv_top), abs(ph["z2_invert_m"] - zv_bot)) <= end_z_tol
                    and t_proj_raw >= 1.0 - 1e-4
                ):
                    th1 = min(th1, 1.0 - trim_v / lh)
                if th1 <= th0 + 1e-5:
                    continue

                t_proj = t_proj_raw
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
                        if horiz_wall_clear < min_horizontal_clearance_m - 1e-6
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

            _, _, _, za_b_pr, za_t_pr = _pipe_point_3d(pa, crit_pair[0])
            _, _, _, zb_b_pr, zb_t_pr = _pipe_point_3d(pb, crit_pair[1])
            gb_prox_iss = (
                _check_potable_below_sewer(
                    pa,
                    pb,
                    z1_bot=za_b_pr,
                    z1_top=za_t_pr,
                    z2_bot=zb_b_pr,
                    z2_top=zb_t_pr,
                    xm=crit_mx,
                    ym=crit_my,
                    clear_v_val=crit_vc,
                    kind_lbl="skew_proximity",
                )
                if crit_hc < min_horizontal_clearance_m - 1e-6
                else None
            )

            clear_ok_prox = bool(worst_margin >= -1e-6 and min_w3 >= min_vertical_clearance_m - 1e-6)
            ok_prox = bool(clear_ok_prox and gb_prox_iss is None)
            if min_w3 <= 0.0:
                prox_code = "PIPE_3D_CLASH"
            elif crit_vc >= 0.0 and (crit_vc < min_vertical_clearance_m - 1e-6 or min_w3 < min_vertical_clearance_m - 1e-6):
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
            if not clear_ok_prox:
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
            if gb_prox_iss is not None:
                issues.append(gb_prox_iss)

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

    # 5. Shared-joint topological connectivity conservation check (`<= 5 mm` direct or bridged via transition segment)
    eff_expected_joints: list[dict[str, Any]] = []
    if expected_joints is not None:
        eff_expected_joints.extend(dict(j) for j in expected_joints)
    if original_pipes is not None:
        eff_expected_joints.extend(_extract_shared_pipe_joints(original_pipes))
    joint_issues = _verify_shared_joint_connectivity(
        norm_pipes,
        eff_expected_joints,
        raw_pipes=pipes,
    )
    if joint_issues:
        issues.extend(joint_issues)

    return {
        "status": "passed" if not issues else "failed",
        "passed": len(issues) == 0,
        "clash_count": len(issues),
        "pipe_count": len(norm_pipes),
        "manhole_count": len(manholes),
        "crossing_count": len(crossings),
        "tank_clash_count": len(tank_clashes),
        "disconnected_joint_count": len(joint_issues),
        "pipes": norm_pipes,
        "manholes": manholes,
        "crossings": crossings,
        "tank_clashes": tank_clashes,
        "issues": issues,
    }


def audit_wwtp_yard_piping_3d(
    spec_or_pipes: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    *,
    tanks: Sequence[Mapping[str, Any]] | None = None,
    min_vertical_clearance_m: float | None = None,
    min_horizontal_clearance_m: float | None = None,
    min_gravity_slope_permille: float | None = None,
    ground_elevation_m: float | None = None,
    min_cover_depth_m: float | None = None,
    original_pipes: Sequence[Mapping[str, Any]] | None = None,
    pre_solve_pipes: Sequence[Mapping[str, Any]] | None = None,
    expected_joints: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Unified 3D WWTP yard-piping clash, sanitary-hierarchy & joint-conservation audit."""
    eff_orig_kw = original_pipes if original_pipes is not None else pre_solve_pipes
    if isinstance(spec_or_pipes, Mapping):
        cfg = dict(spec_or_pipes)
        g_m, _, _, _, _ = _resolve_wwtp_datum_and_defaults(cfg)
        eff_tanks = tanks if tanks is not None else (cfg.get("tanks") if "tanks" in cfg and cfg["tanks"] is not None else DEFAULT_YARD_TANKS)
        eff_pipes = cfg.get("pipes") if "pipes" in cfg and cfg["pipes"] is not None else [
            {
                **p,
                "z1_invert_m": round(float(p["z1_invert_m"]) + g_m, 4),
                "z2_invert_m": round(float(p["z2_invert_m"]) + g_m, 4),
            }
            for p in DEFAULT_YARD_PIPES
        ]
        eff_v = float(cfg.get("min_vertical_clearance_m", 0.15)) if min_vertical_clearance_m is None else float(min_vertical_clearance_m)
        eff_h = float(cfg.get("min_horizontal_clearance_m", 0.50)) if min_horizontal_clearance_m is None else float(min_horizontal_clearance_m)
        eff_s = float(cfg.get("min_gravity_slope_permille", 1.0)) if min_gravity_slope_permille is None else float(min_gravity_slope_permille)
        eff_g = g_m if ground_elevation_m is None else float(ground_elevation_m)
        eff_cov = cfg.get("min_cover_depth_m") if min_cover_depth_m is None else min_cover_depth_m
        eff_orig_pipes = (
            eff_orig_kw
            if eff_orig_kw is not None
            else (cfg.get("original_pipes") or cfg.get("pre_solve_pipes") or cfg.get("reference_pipes"))
        )
        eff_exp_joints = (
            expected_joints
            if expected_joints is not None
            else (cfg.get("expected_joints") or cfg.get("expected_connections"))
        )
    else:
        eff_pipes = list(spec_or_pipes)
        eff_tanks = tanks
        eff_v = 0.15 if min_vertical_clearance_m is None else float(min_vertical_clearance_m)
        eff_h = 0.50 if min_horizontal_clearance_m is None else float(min_horizontal_clearance_m)
        eff_s = 1.0 if min_gravity_slope_permille is None else float(min_gravity_slope_permille)
        eff_g = ground_elevation_m
        eff_cov = min_cover_depth_m
        eff_orig_pipes = eff_orig_kw
        eff_exp_joints = expected_joints
    return audit_yard_piping_clashes(
        eff_pipes,
        tanks=eff_tanks,
        min_vertical_clearance_m=eff_v,
        min_horizontal_clearance_m=eff_h,
        min_gravity_slope_permille=eff_s,
        ground_elevation_m=eff_g,
        min_cover_depth_m=float(eff_cov) if eff_cov is not None else None,
        original_pipes=eff_orig_pipes,
        expected_joints=eff_exp_joints,
    )


def _tank_signed_dist_and_normal(t_spec: Mapping[str, Any], px: float, py: float) -> tuple[float, float, float]:
    """Return `(signed_outside_dist_m, nx, ny)` where `0` lies on the tank outer boundary (`< 0` inside)."""
    if t_spec["shape"] == "circular":
        dx_c = px - float(t_spec["cx_m"])
        dy_c = py - float(t_spec["cy_m"])
        d_c = math.hypot(dx_c, dy_c)
        r_m = float(t_spec["r_m"])
        if d_c > 1e-9:
            return d_c - r_m, dx_c / d_c, dy_c / d_c
        return -r_m, 1.0, 0.0
    rx0_b, ry0_b, rx1_b, ry1_b = t_spec["bbox"]
    dx_out = max(rx0_b - px, 0.0, px - rx1_b)
    dy_out = max(ry0_b - py, 0.0, py - ry1_b)
    if dx_out > 0.0 or dy_out > 0.0:
        d_out = math.hypot(dx_out, dy_out)
        nx = (1.0 if px > rx1_b else (-1.0 if px < rx0_b else 0.0)) * (dx_out / max(d_out, 1e-9))
        ny = (1.0 if py > ry1_b else (-1.0 if py < ry0_b else 0.0)) * (dy_out / max(d_out, 1e-9))
        return d_out, nx, ny
    dists = (
        (px - rx0_b, -1.0, 0.0),
        (rx1_b - px, 1.0, 0.0),
        (py - ry0_b, 0.0, -1.0),
        (ry1_b - py, 0.0, 1.0),
    )
    d_in, nx_f, ny_f = min(dists, key=lambda it: it[0])
    return -d_in, nx_f, ny_f


def _lp_solution_failed(solution: Any) -> bool:
    return isinstance(solution, Mapping) and (
        solution.get("passed") is False or solution.get("status", "passed") != "passed"
    )


def auto_resolve_wwtp_yard_clashes(
    spec: Mapping[str, Any],
    *,
    elevation_solver: str | None = None,
) -> dict[str, Any]:
    """Deterministic 2-stage WWTP yard-piping auto-router & vertical-profile solver (GB 50014 / GB 50289).

    Stage 1 (Planar Orthogonal A* Rerouting):
      Routes colliding horizontal pipes around treatment tank footprints, vertical risers, and parallel/skew
      trench corridors using deterministic 4-way Manhattan A* with outward tank-nozzle portals and bend-cost
      regularization (`>= 3.0 m` minimum leg length so manhole benching collars never self-clash).

    Stage 2 (Vertical Invert & Sanitary-Hierarchy Solver):
      Supports `elevation_solver="heuristic"` (default) and `elevation_solver="lp"` (Global Minimum-Excavation
      Linear Program / Dual-Simplex solver enforcing GB 50014 per-DN slopes, manhole drops & crown matching,
      min/max cover depths, and GB 50289 potable-over-sewer vertical clearances).
    """
    cfg = dict(spec or {})
    preserve_xy = _parse_optional_bool(cfg.get("preserve_endpoint_xy"), field_name="preserve_endpoint_xy")
    raw_es = elevation_solver if elevation_solver is not None else cfg.get("elevation_solver", "heuristic")
    eff_es = str(raw_es or "heuristic").strip().lower()
    if eff_es not in {"heuristic", "lp", "simplex"}:
        raise ValueError(f"unsupported elevation_solver={raw_es!r}; expected 'heuristic' or 'lp'")
    use_lp_solver = eff_es in {"lp", "simplex"}

    ground_m, _, elevation_datum, _, _ = _resolve_wwtp_datum_and_defaults(cfg)
    tanks_raw = list(cfg.get("tanks") if "tanks" in cfg and cfg["tanks"] is not None else DEFAULT_YARD_TANKS)
    if "pipes" in cfg and cfg["pipes"] is not None:
        raw_pipes = [dict(p) for p in cfg["pipes"]]
    else:
        raw_pipes = [
            {
                **p,
                "z1_invert_m": round(float(p["z1_invert_m"]) + ground_m, 4),
                "z2_invert_m": round(float(p["z2_invert_m"]) + ground_m, 4),
            }
            for p in DEFAULT_YARD_PIPES
        ]

    min_v_clear = float(cfg.get("min_vertical_clearance_m", 0.15))
    min_h_clear = float(cfg.get("min_horizontal_clearance_m", 0.50))
    min_slope = float(cfg.get("min_gravity_slope_permille", 1.0))
    min_cover = float(cfg.get("min_cover_depth_m", 0.70))

    audit_spec = {**cfg, "tanks": tanks_raw, "pipes": raw_pipes, "min_cover_depth_m": min_cover}
    if use_lp_solver:
        audit_spec["elevation_solver"] = "lp"
    initial_audit = audit_wwtp_yard_piping_3d(audit_spec)
    # A router cannot infer a missing endpoint or invent a valid pipe diameter.
    # Keep the original network and its diagnostics instead of silently deleting
    # the invalid segment and certifying the remaining (possibly empty) drawing.
    invalid_input = any(
        issue["code"] in {"ZERO_LENGTH_PIPE", "INVALID_PIPE_DIAMETER"} for issue in initial_audit["issues"]
    )
    if invalid_input or (initial_audit["passed"] and not use_lp_solver):
        passed = initial_audit["passed"] and not _lp_solution_failed(cfg.get("lp_invert_solution"))
        return {
            "status": "passed" if passed else "partial",
            "passed": passed,
            "elevation_solver": "lp" if use_lp_solver else "heuristic",
            "ground_elevation_m": ground_m,
            "elevation_datum": elevation_datum or ("相对标高" if abs(ground_m) < 1e-6 else "绝对高程"),
            "min_cover_depth_m": min_cover,
            "before_clash_count": initial_audit["clash_count"],
            "after_clash_count": initial_audit["clash_count"],
            "rerouted_pipe_ids": [],
            "regraded_pipe_ids": [],
            "added_bend_manhole_count": 0,
            "before_issues": initial_audit["issues"],
            "after_issues": initial_audit["issues"],
            "resolved_pipes": raw_pipes,
            "resolved_spec": audit_spec,
            "final_audit": initial_audit,
        }

    parsed_tanks = [tp for ti, tk in enumerate(tanks_raw) if (tp := _parse_tank_spec(tk, ti)) is not None]

    def _pipe_geom_meta(p_dict: Mapping[str, Any], fallback_idx: int) -> dict[str, Any]:
        pid = str(p_dict.get("id") or p_dict.get("pipe_id") or f"P-{fallback_idx + 1:02d}")
        dn_mm = max(50.0, abs(float(p_dict.get("dn_mm", 500.0))) or 500.0)
        dn_m = dn_mm / 1000.0
        wall_t = max(0.012, 0.08 * dn_m)
        od_m = dn_m + 2.0 * wall_t
        sys_str = str(p_dict.get("system") or p_dict.get("medium") or "工艺管道")
        sys_grp = _classify_pipe_system(sys_str)
        is_press = _infer_pipe_pressure_mode(p_dict)
        return {
            **p_dict,
            "id": pid,
            "dn_mm": dn_mm,
            "dn_m": dn_m,
            "wall_t_m": wall_t,
            "outer_d_m": od_m,
            "system": sys_str,
            "system_group": sys_grp,
            "pressure_pipe": is_press,
            "steel_casing": bool(_parse_optional_bool(p_dict.get("steel_casing"), field_name="steel_casing")),
            "x1_m": float(p_dict["x1_m"]),
            "y1_m": float(p_dict["y1_m"]),
            "z1_invert_m": float(p_dict["z1_invert_m"]),
            "x2_m": float(p_dict["x2_m"]),
            "y2_m": float(p_dict["y2_m"]),
            "z2_invert_m": float(p_dict["z2_invert_m"]),
        }

    meta_pipes = [_pipe_geom_meta(p, idx) for idx, p in enumerate(raw_pipes)]

    riser_pipes = [mp for mp in meta_pipes if math.hypot(mp["x2_m"] - mp["x1_m"], mp["y2_m"] - mp["y1_m"]) <= 1e-6]
    horiz_pipes = [mp for mp in meta_pipes if math.hypot(mp["x2_m"] - mp["x1_m"], mp["y2_m"] - mp["y1_m"]) > 1e-6]

    # Site bounding box for deterministic routing grid
    all_xs = [c for mp in meta_pipes for c in (mp["x1_m"], mp["x2_m"])] + [
        c for tk in parsed_tanks for c in (tk["bbox"][0], tk["bbox"][2])
    ]
    all_ys = [c for mp in meta_pipes for c in (mp["y1_m"], mp["y2_m"])] + [
        c for tk in parsed_tanks for c in (tk["bbox"][1], tk["bbox"][3])
    ]
    site_x0 = (min(all_xs) if all_xs else 0.0) - 16.0
    site_x1 = (max(all_xs) if all_xs else 100.0) + 16.0
    site_y0 = (min(all_ys) if all_ys else 0.0) - 16.0
    site_y1 = (max(all_ys) if all_ys else 100.0) + 16.0

    # Priority order: larger gravity trunks keep straight alignments first; smaller/pressurized lines route around
    ordered_h_indices = sorted(
        range(len(horiz_pipes)),
        key=lambda i: (
            1 if horiz_pipes[i]["pressure_pipe"] else 0,
            -horiz_pipes[i]["dn_mm"],
            i,
        ),
    )

    def _seg_hits_any_tank(
        ax: float,
        ay: float,
        bx: float,
        by: float,
        r_pipe: float,
        *,
        allow_start_tank: str | None = None,
        allow_end_tank: str | None = None,
        pad_extra: float = 0.45,
    ) -> bool:
        seg_len = math.hypot(bx - ax, by - ay)
        if seg_len <= 1e-6:
            return False
        for tk in parsed_tanks:
            tid = tk["id"]
            ta_clip, tb_clip = 0.0, 1.0
            if tid == allow_start_tank:
                ta_clip = min(0.48, (r_pipe + 0.40) / seg_len)
            if tid == allow_end_tank:
                tb_clip = max(ta_clip + 1e-4, 1.0 - min(0.48, (r_pipe + 0.40) / seg_len))
            if tb_clip <= ta_clip + 1e-5:
                continue
            sx1 = ax + ta_clip * (bx - ax)
            sy1 = ay + ta_clip * (by - ay)
            sx2 = ax + tb_clip * (bx - ax)
            sy2 = ay + tb_clip * (by - ay)
            eff_r = r_pipe + pad_extra
            if tk["shape"] == "circular":
                if _segment_circle_clip_2d(sx1, sy1, sx2, sy2, tk["cx_m"], tk["cy_m"], tk["r_m"] + eff_r) is not None:
                    return True
            else:
                rx0, ry0, rx1, ry1 = tk["bbox"]
                if _segment_rect_clip_2d(sx1, sy1, sx2, sy2, rx0 - eff_r, ry0 - eff_r, rx1 + eff_r, ry1 + eff_r) is not None:
                    return True
        return False

    def _seg_hits_any_riser(ax: float, ay: float, bx: float, by: float, od_m: float, sys_grp: str, is_press: bool) -> bool:
        for rv in riser_pipes:
            xv, yv = rv["x1_m"], rv["y1_m"]
            # Allow genuine endpoint connection at top/bottom of same-system riser
            if is_press == rv["pressure_pipe"] and sys_grp == rv["system_group"]:
                if math.hypot(ax - xv, ay - yv) <= 0.12 or math.hypot(bx - xv, by - yv) <= 0.12:
                    lh = math.hypot(bx - ax, by - ay)
                    tp = ((xv - ax) * (bx - ax) + (yv - ay) * (by - ay)) / max(lh * lh, 1e-12)
                    if tp <= 1e-4 or tp >= 1.0 - 1e-4:
                        continue
            req_r = 0.5 * (od_m + rv["outer_d_m"]) + min_h_clear + 0.20
            if _segment_circle_clip_2d(ax, ay, bx, by, xv, yv, req_r) is not None:
                return True
        return False

    placed_2d_segs: list[dict[str, Any]] = []

    def _seg_parallel_or_skew_clash_with_placed(
        ax: float,
        ay: float,
        bx: float,
        by: float,
        od_m: float,
        sys_grp: str,
        is_press: bool,
        owner_root: str,
    ) -> tuple[bool, int]:
        """Return `(blocked, wide_crossing_count)` against already placed 2D segments."""
        la = math.hypot(bx - ax, by - ay)
        if la <= 1e-6:
            return False, 0
        wide_crossings = 0
        for prev in placed_2d_segs:
            if prev["owner_root"] == owner_root:
                continue
            px1, py1, px2, py2 = prev["x1"], prev["y1"], prev["x2"], prev["y2"]
            lb = math.hypot(px2 - px1, py2 - py1)
            if lb <= 1e-6:
                continue
            req_h = 0.5 * (od_m + prev["od_m"]) + min_h_clear + 0.18
            sin_th = abs((bx - ax) * (py2 - py1) - (by - ay) * (px2 - px1)) / (la * lb)

            # End-to-end runs leaving a shared node in opposite directions are
            # continuous even when collinear. Parallel runs doubling back are not.
            shares_ep = False
            if is_press == prev["is_press"] and sys_grp == prev["sys_grp"]:
                joint_tol = 0.02 if is_press else 0.25
                dot = (bx - ax) * (px2 - px1) + (by - ay) * (py2 - py1)
                for ea_x, ea_y, sign_a in ((ax, ay, 1), (bx, by, -1)):
                    for eb_x, eb_y, sign_b in ((px1, py1, 1), (px2, py2, -1)):
                        if math.hypot(ea_x - eb_x, ea_y - eb_y) <= joint_tol and (
                            sin_th >= 0.43 or sign_a * sign_b * dot < 0
                        ):
                            shares_ep = True
            if shares_ep:
                continue

            if sin_th <= 0.35:
                # Parallel or shallow-skew alignment: require full horizontal trench clearance everywhere!
                _, _, d2d = _closest_points_segments_nd((ax, ay), (bx, by), (px1, py1), (px2, py2))
                if d2d < req_h:
                    return True, wide_crossings
                continue

            # Wide-angle crossing (`sin_th > 0.35`, e.g. 90 deg orthogonal): allow clean interior crossing
            # (Stage 2 separates Z!), but forbid near-endpoint grazing where segments don't cleanly cross!
            hit_2d = _segment_intersection_2d(ax, ay, bx, by, px1, py1, px2, py2)
            if hit_2d is not None:
                _, _, ta_h, tb_h = hit_2d
                # Keep crossings >= 1.2 m away from unshared pipe endpoints/bends
                if (
                    ta_h * la < 1.1
                    or (1.0 - ta_h) * la < 1.1
                    or tb_h * lb < 1.1
                    or (1.0 - tb_h) * lb < 1.1
                ):
                    return True, wide_crossings
                wide_crossings += 1
            else:
                _, _, d2d = _closest_points_segments_nd((ax, ay), (bx, by), (px1, py1), (px2, py2))
                if d2d < req_h:
                    return True, wide_crossings
        return False, wide_crossings

    def _portal_outside_tanks(px: float, py: float, r_pipe: float) -> tuple[float, float, float, float, str | None]:
        """Return `(adj_x, adj_y, portal_x, portal_y, tank_id)` ensuring perpendicular exit from any tank wall."""
        for tk in parsed_tanks:
            sd, nx, ny = _tank_signed_dist_and_normal(tk, px, py)
            if sd < -0.60:
                # Endpoint mistakenly placed deep inside tank: project onto outer wall first
                wx = px - sd * nx
                wy = py - sd * ny
                stub = max(3.0, r_pipe + 1.4)
                return wx, wy, wx + stub * nx, wy + stub * ny, tk["id"]
            if abs(sd) <= 0.60:
                stub = max(3.0, r_pipe + 1.4)
                return px, py, px + stub * nx, py + stub * ny, tk["id"]
        return px, py, px, py, None

    def _route_pipe_astar_2d(mp: Mapping[str, Any]) -> list[tuple[float, float]] | None:
        r_pipe = 0.5 * float(mp["outer_d_m"])
        od_m = float(mp["outer_d_m"])
        sys_grp = str(mp["system_group"])
        is_press = bool(mp["pressure_pipe"])
        pid = str(mp["id"])

        sx, sy, psx, psy, start_tk = _portal_outside_tanks(float(mp["x1_m"]), float(mp["y1_m"]), r_pipe)
        ex, ey, pex, pey, end_tk = _portal_outside_tanks(float(mp["x2_m"]), float(mp["y2_m"]), r_pipe)

        # Build an adaptive non-uniform orthogonal Hanan/corridor grid containing exact portals + tank/pipe clearance lines
        cand_xs: list[float] = [psx, pex]
        cand_ys: list[float] = [psy, pey]
        tank_margin = max(2.2, r_pipe + min_h_clear + 1.2)
        for tk in parsed_tanks:
            bx0, by0, bx1, by1 = tk["bbox"]
            for off in (tank_margin, tank_margin + 2.8, tank_margin + 5.6):
                cand_xs.extend((bx0 - off, bx1 + off))
                cand_ys.extend((by0 - off, by1 + off))
        for rv in riser_pipes:
            roff = 0.5 * (od_m + rv["outer_d_m"]) + min_h_clear + 1.2
            cand_xs.extend((rv["x1_m"] - roff, rv["x1_m"] + roff))
            cand_ys.extend((rv["y1_m"] - roff, rv["y1_m"] + roff))
        for prev in placed_2d_segs:
            poff = 0.5 * (od_m + prev["od_m"]) + min_h_clear + 0.9
            if abs(prev["y1"] - prev["y2"]) <= 0.2:
                cand_ys.extend((prev["y1"] - poff, prev["y1"] + poff, prev["y1"] - 2.0 * poff, prev["y1"] + 2.0 * poff))
            if abs(prev["x1"] - prev["x2"]) <= 0.2:
                cand_xs.extend((prev["x1"] - poff, prev["x1"] + poff, prev["x1"] - 2.0 * poff, prev["x1"] + 2.0 * poff))
            cand_xs.extend((prev["x1"] - poff, prev["x1"] + poff, prev["x2"] - poff, prev["x2"] + poff))
            cand_ys.extend((prev["y1"] - poff, prev["y1"] + poff, prev["y2"] - poff, prev["y2"] + poff))

        # Add regular 3.5 m background grid lines while keeping non-portal grid spacing >= 2.6 m (except exact psx/pex)
        step_bg = max(3.5, (site_x1 - site_x0) / 42.0, (site_y1 - site_y0) / 42.0)
        gx_cur = site_x0
        while gx_cur <= site_x1 + 1e-6:
            cand_xs.append(gx_cur)
            gx_cur += step_bg
        gy_cur = site_y0
        while gy_cur <= site_y1 + 1e-6:
            cand_ys.append(gy_cur)
            gy_cur += step_bg

        def _dedup_axis(vals: Sequence[float], pinned: tuple[float, float]) -> list[float]:
            out_v: list[float] = [round(pinned[0], 3)]
            if abs(pinned[1] - pinned[0]) > 1e-3:
                out_v.append(round(pinned[1], 3))
            for v in sorted(vals):
                rv_f = round(float(v), 3)
                if any(abs(rv_f - pv) < 0.35 for pv in out_v):
                    continue
                out_v.append(rv_f)
            out_v.sort()
            return out_v

        xs_grid = _dedup_axis(cand_xs, (psx, pex))
        ys_grid = _dedup_axis(cand_ys, (psy, pey))
        ix_start = min(range(len(xs_grid)), key=lambda k: abs(xs_grid[k] - psx))
        iy_start = min(range(len(ys_grid)), key=lambda k: abs(ys_grid[k] - psy))
        ix_goal = min(range(len(xs_grid)), key=lambda k: abs(xs_grid[k] - pex))
        iy_goal = min(range(len(ys_grid)), key=lambda k: abs(ys_grid[k] - pey))

        nx_g, ny_g = len(xs_grid), len(ys_grid)

        def _heur(ix: int, iy: int) -> float:
            return abs(xs_grid[ix] - xs_grid[ix_goal]) + abs(ys_grid[iy] - ys_grid[iy_goal])

        # State: (ix, iy, dir_idx) where dir_idx in {-1, 0(+x), 1(-x), 2(+y), 3(-y)}
        # Forbid turning until current straight run length >= 3.0 m so every bend leg >= 3.0 m!
        start_state = (ix_start, iy_start, -1, 99.0)
        pq: list[tuple[float, float, int, int, int, int, float]] = [
            (_heur(ix_start, iy_start), _heur(ix_start, iy_start), 0, ix_start, iy_start, -1, 99.0)
        ]
        best_g: dict[tuple[int, int, int, int], float] = {(ix_start, iy_start, -1, 1): 0.0}
        came_from: dict[tuple[int, int, int, int], tuple[int, int, int, int]] = {}
        goal_key: tuple[int, int, int, int] | None = None

        dirs = ((1, 0, 0), (-1, 0, 1), (0, 1, 2), (0, -1, 3))
        opp_dir = {0: 1, 1: 0, 2: 3, 3: 2}

        while pq:
            _f, _h, turns, ix, iy, d_prev, run_len = heapq.heappop(pq)
            run_bucket = 1 if run_len >= 3.0 - 1e-6 else 0
            cur_key = (ix, iy, d_prev, run_bucket)
            g_cur = best_g.get(cur_key)
            if g_cur is None or (_f - _h) > g_cur + 1e-7:
                continue
            if ix == ix_goal and iy == iy_goal and (run_len >= 3.0 - 1e-6 or d_prev == -1):
                goal_key = cur_key
                break

            x_a, y_a = xs_grid[ix], ys_grid[iy]
            for dx_i, dy_i, d_nxt in dirs:
                if d_prev != -1 and d_nxt == opp_dir[d_prev]:
                    continue
                is_turn = d_prev != -1 and d_nxt != d_prev
                if is_turn and run_len < 3.0 - 1e-6:
                    continue
                nix, niy = ix + dx_i, iy + dy_i
                if not (0 <= nix < nx_g and 0 <= niy < ny_g):
                    continue
                x_b, y_b = xs_grid[nix], ys_grid[niy]
                seg_l = math.hypot(x_b - x_a, y_b - y_a)
                if seg_l <= 1e-6:
                    continue
                if _seg_hits_any_tank(x_a, y_a, x_b, y_b, r_pipe, pad_extra=0.45):
                    continue
                if _seg_hits_any_riser(x_a, y_a, x_b, y_b, od_m, sys_grp, is_press):
                    continue
                blocked_p, n_xings = _seg_parallel_or_skew_clash_with_placed(
                    x_a, y_a, x_b, y_b, od_m, sys_grp, is_press, pid
                )
                if blocked_p:
                    continue
                new_run = (run_len + seg_l) if (d_prev == d_nxt) else seg_l
                if nix == ix_goal and niy == iy_goal and new_run < 3.0 - 1e-6 and is_turn:
                    continue
                nbucket = 1 if new_run >= 3.0 - 1e-6 else 0
                nxt_key = (nix, niy, d_nxt, nbucket)
                step_cost = seg_l + (2.5 if is_turn else 0.0) + 2.2 * float(n_xings)
                ng = g_cur + step_cost
                if ng + 1e-7 < best_g.get(nxt_key, float("inf")):
                    best_g[nxt_key] = ng
                    came_from[nxt_key] = cur_key
                    h_nxt = _heur(nix, niy)
                    heapq.heappush(
                        pq,
                        (ng + h_nxt, h_nxt, turns + (1 if is_turn else 0), nix, niy, d_nxt, new_run),
                    )

        if goal_key is None:
            return None

        raw_pts: list[tuple[float, float]] = []
        ck: tuple[int, int, int, int] | None = goal_key
        while ck is not None:
            raw_pts.append((xs_grid[ck[0]], ys_grid[ck[1]]))
            ck = came_from.get(ck)
        raw_pts.reverse()

        full_pts: list[tuple[float, float]] = []
        if math.hypot(psx - sx, psy - sy) > 1e-4:
            full_pts.append((sx, sy))
        full_pts.extend(raw_pts)
        if math.hypot(pex - ex, pey - ey) > 1e-4:
            full_pts.append((ex, ey))

        # Simplify collinear intermediate vertices
        simp: list[tuple[float, float]] = []
        for pt in full_pts:
            if simp and math.hypot(pt[0] - simp[-1][0], pt[1] - simp[-1][1]) <= 1e-4:
                continue
            while len(simp) >= 2:
                ax_s, ay_s = simp[-2]
                bx_s, by_s = simp[-1]
                cx_s, cy_s = pt
                l1 = math.hypot(bx_s - ax_s, by_s - ay_s)
                l2 = math.hypot(cx_s - bx_s, cy_s - by_s)
                cross_p = abs((bx_s - ax_s) * (cy_s - by_s) - (by_s - ay_s) * (cx_s - bx_s))
                dot_p = (bx_s - ax_s) * (cx_s - bx_s) + (by_s - ay_s) * (cy_s - by_s)
                if cross_p <= 1e-3 * max(1.0, l1 * l2) and dot_p >= 0.0:
                    simp.pop()
                else:
                    break
            simp.append((round(pt[0], 3), round(pt[1], 3)))
        return simp if len(simp) >= 2 else None

    expanded_pipes_by_orig: dict[int, list[dict[str, Any]]] = {}
    endpoint_fields = ("fixed_z", "min_z", "max_z", "ground_z")
    rerouted_pipe_ids: list[str] = []
    added_bend_manholes = 0

    for h_idx in ordered_h_indices:
        mp = horiz_pipes[h_idx]
        r_p = 0.5 * mp["outer_d_m"]
        _, _, _, _, st_tk = _portal_outside_tanks(mp["x1_m"], mp["y1_m"], r_p)
        _, _, _, _, en_tk = _portal_outside_tanks(mp["x2_m"], mp["y2_m"], r_p)

        straight_bad = (
            _seg_hits_any_tank(
                mp["x1_m"],
                mp["y1_m"],
                mp["x2_m"],
                mp["y2_m"],
                r_p,
                allow_start_tank=st_tk,
                allow_end_tank=en_tk,
                pad_extra=0.02,
            )
            or _seg_hits_any_riser(
                mp["x1_m"],
                mp["y1_m"],
                mp["x2_m"],
                mp["y2_m"],
                mp["outer_d_m"],
                mp["system_group"],
                mp["pressure_pipe"],
            )
            or _seg_parallel_or_skew_clash_with_placed(
                mp["x1_m"],
                mp["y1_m"],
                mp["x2_m"],
                mp["y2_m"],
                mp["outer_d_m"],
                mp["system_group"],
                mp["pressure_pipe"],
                mp["id"],
            )[0]
        )

        if not straight_bad:
            expanded_pipes_by_orig[h_idx] = [dict(mp)]
            placed_2d_segs.append(
                {
                    "x1": mp["x1_m"],
                    "y1": mp["y1_m"],
                    "x2": mp["x2_m"],
                    "y2": mp["y2_m"],
                    "od_m": mp["outer_d_m"],
                    "sys_grp": mp["system_group"],
                    "is_press": mp["pressure_pipe"],
                    "owner_root": mp["id"],
                }
            )
            continue

        # Prefer a detour between the supplied manholes over relocating both.
        # A fixed connection inside a tank must not silently snap to its wall.
        poly_pts = _route_pipe_astar_2d(mp)
        if preserve_xy and poly_pts:
            start, end = (mp["x1_m"], mp["y1_m"]), (mp["x2_m"], mp["y2_m"])
            if math.dist(poly_pts[0], start) > 0.001 or math.dist(poly_pts[-1], end) > 0.001:
                poly_pts = None
            else:
                poly_pts[0], poly_pts[-1] = start, end
        if not preserve_xy and poly_pts is None and st_tk is None and en_tk is None:
            dx_m = mp["x2_m"] - mp["x1_m"]
            dy_m = mp["y2_m"] - mp["y1_m"]
            lm_p = math.hypot(dx_m, dy_m)
            nx_m, ny_m = -dy_m / lm_p, dx_m / lm_p
            base_shift = mp["outer_d_m"] + min_h_clear + 0.35
            shifted_mp_for_astar: dict[str, Any] | None = None
            for mul_k in range(1, 14):
                for sgn_m in (1.0, -1.0):
                    sh = sgn_m * (base_shift + 0.70 * (mul_k - 1))
                    cx1_s = round(mp["x1_m"] + sh * nx_m, 3)
                    cy1_s = round(mp["y1_m"] + sh * ny_m, 3)
                    cx2_s = round(mp["x2_m"] + sh * nx_m, 3)
                    cy2_s = round(mp["y2_m"] + sh * ny_m, 3)
                    if not (
                        _seg_hits_any_tank(cx1_s, cy1_s, cx2_s, cy2_s, r_p, pad_extra=0.05)
                        or _seg_hits_any_riser(cx1_s, cy1_s, cx2_s, cy2_s, mp["outer_d_m"], mp["system_group"], mp["pressure_pipe"])
                        or _seg_parallel_or_skew_clash_with_placed(
                            cx1_s, cy1_s, cx2_s, cy2_s, mp["outer_d_m"], mp["system_group"], mp["pressure_pipe"], mp["id"]
                        )[0]
                    ):
                        poly_pts = [(cx1_s, cy1_s), (cx2_s, cy2_s)]
                        break
                    # Record first shifted endpoint pair whose start & end themselves clear placed corridors/tanks
                    if shifted_mp_for_astar is None:
                        ep_ok = not _seg_hits_any_tank(cx1_s, cy1_s, cx1_s + 0.01 * dx_m / lm_p, cy1_s + 0.01 * dy_m / lm_p, r_p, pad_extra=0.45) and not _seg_hits_any_tank(cx2_s - 0.01 * dx_m / lm_p, cy2_s - 0.01 * dy_m / lm_p, cx2_s, cy2_s, r_p, pad_extra=0.45)
                        if ep_ok and all(
                            min(
                                _closest_points_segments_nd((cx1_s, cy1_s), (cx1_s, cy1_s), (pr["x1"], pr["y1"]), (pr["x2"], pr["y2"]))[2],
                                _closest_points_segments_nd((cx2_s, cy2_s), (cx2_s, cy2_s), (pr["x1"], pr["y1"]), (pr["x2"], pr["y2"]))[2],
                            ) >= 0.5 * (mp["outer_d_m"] + pr["od_m"]) + min_h_clear + 0.25
                            for pr in placed_2d_segs
                        ):
                            shifted_mp_for_astar = {**mp, "x1_m": cx1_s, "y1_m": cy1_s, "x2_m": cx2_s, "y2_m": cy2_s}
                if poly_pts is not None:
                    break
            if poly_pts is None and shifted_mp_for_astar is not None:
                poly_pts = _route_pipe_astar_2d(shifted_mp_for_astar)

        if poly_pts is None or len(poly_pts) < 2:
            expanded_pipes_by_orig[h_idx] = [dict(mp)]
            continue

        rerouted_pipe_ids.append(mp["id"])
        n_segs = len(poly_pts) - 1
        added_bend_manholes += max(0, n_segs - 1)
        seg_lens = [
            math.hypot(poly_pts[k + 1][0] - poly_pts[k][0], poly_pts[k + 1][1] - poly_pts[k][1])
            for k in range(n_segs)
        ]
        tot_len = max(1e-6, sum(seg_lens))
        acc_l = 0.0
        sub_pipes: list[dict[str, Any]] = []
        for k in range(n_segs):
            f0 = acc_l / tot_len
            acc_l += seg_lens[k]
            f1 = acc_l / tot_len
            z1_k = mp["z1_invert_m"] + f0 * (mp["z2_invert_m"] - mp["z1_invert_m"])
            z2_k = mp["z1_invert_m"] + f1 * (mp["z2_invert_m"] - mp["z1_invert_m"])
            sub_id = mp["id"] if n_segs == 1 else f"{mp['id']}-S{k + 1}"
            sub_p = {
                **mp,
                "id": sub_id,
                "parent_pipe_id": mp["id"],
                "x1_m": poly_pts[k][0],
                "y1_m": poly_pts[k][1],
                "z1_invert_m": round(z1_k, 4),
                "x2_m": poly_pts[k + 1][0],
                "y2_m": poly_pts[k + 1][1],
                "z2_invert_m": round(z2_k, 4),
            }
            # Original endpoint elevations belong only to the first and last
            # legs. Copying both pins to every intermediate bend can make an
            # otherwise feasible gravity profile impossible.
            for field in endpoint_fields:
                if k > 0:
                    sub_p.pop(f"{field}1_m", None)
                if k < n_segs - 1:
                    sub_p.pop(f"{field}2_m", None)
            sub_pipes.append(sub_p)
            placed_2d_segs.append(
                {
                    "x1": sub_p["x1_m"],
                    "y1": sub_p["y1_m"],
                    "x2": sub_p["x2_m"],
                    "y2": sub_p["y2_m"],
                    "od_m": mp["outer_d_m"],
                    "sys_grp": mp["system_group"],
                    "is_press": mp["pressure_pipe"],
                    "owner_root": mp["id"],
                }
            )
        expanded_pipes_by_orig[h_idx] = sub_pipes

    working_pipes: list[dict[str, Any]] = []
    for h_idx in range(len(horiz_pipes)):
        working_pipes.extend(expanded_pipes_by_orig[h_idx])
    for rv in riser_pipes:
        working_pipes.append(dict(rv))

    orig_z_snapshot = {p["id"]: (p["z1_invert_m"], p["z2_invert_m"]) for p in working_pipes}

    # Stage 2: Deterministic Vertical Profile, Cover Depth, Gravity Slope & Sanitary-Hierarchy Solver
    target_slope_ratio = max(min_slope, 1.5) / 1000.0
    v_margin = min_v_clear + 0.06

    def _max_allowable_invert(wp: Mapping[str, Any]) -> float:
        return ground_m - min_cover - float(wp["dn_m"]) - float(wp["wall_t_m"]) - 0.03

    def _propagate_slopes_and_manhole_continuity() -> None:
        # 1. Enforce minimum cover depth on every horizontal pipe
        for wp in working_pipes:
            hlen_w = math.hypot(wp["x2_m"] - wp["x1_m"], wp["y2_m"] - wp["y1_m"])
            if hlen_w <= 1e-6:
                if not wp["pressure_pipe"] and wp["z1_invert_m"] - wp["z2_invert_m"] <= 1e-4:
                    wp["z1_invert_m"] = min(wp["z1_invert_m"], ground_m - min_cover - 0.10)
                    wp["z2_invert_m"] = wp["z1_invert_m"] - max(0.50, abs(wp["z2_invert_m"] - wp["z1_invert_m"]) + 0.50)
                continue
            z_cap = _max_allowable_invert(wp)
            if wp["z1_invert_m"] > z_cap:
                wp["z1_invert_m"] = z_cap
            if wp["z2_invert_m"] > z_cap:
                wp["z2_invert_m"] = z_cap

        # 2. Propagate positive gravity slope + shared-manhole invert/elbow continuity across multiple passes
        for _ in range(len(working_pipes) + 2):
            changed = False
            for wp in working_pipes:
                if wp["pressure_pipe"]:
                    continue
                hlen_w = math.hypot(wp["x2_m"] - wp["x1_m"], wp["y2_m"] - wp["y1_m"])
                if hlen_w <= 1e-6:
                    continue
                req_z2 = wp["z1_invert_m"] - target_slope_ratio * hlen_w
                if wp["z2_invert_m"] > req_z2 + 1e-6:
                    wp["z2_invert_m"] = req_z2
                    changed = True

            # Manhole continuity: for same-system pipes where pipe A ends at pipe B's start
            for i_a, pa_w in enumerate(working_pipes):
                for i_b, pb_w in enumerate(working_pipes):
                    if i_a == i_b:
                        continue
                    if pa_w["pressure_pipe"] != pb_w["pressure_pipe"] or pa_w["system_group"] != pb_w["system_group"]:
                        continue
                    tol_ep = 0.02 if pa_w["pressure_pipe"] else 0.25
                    if math.hypot(pa_w["x2_m"] - pb_w["x1_m"], pa_w["y2_m"] - pb_w["y1_m"]) <= tol_ep:
                        if pa_w["pressure_pipe"]:
                            # Connected pressure sub-segments share continuous invert at bend elbow
                            z_joint = min(pa_w["z2_invert_m"], pb_w["z1_invert_m"])
                            if abs(pa_w["z2_invert_m"] - z_joint) > 1e-6 or abs(pb_w["z1_invert_m"] - z_joint) > 1e-6:
                                pa_w["z2_invert_m"] = z_joint
                                pb_w["z1_invert_m"] = z_joint
                                changed = True
                        else:
                            # Gravity manhole: outgoing invert <= incoming invert
                            if pb_w["z1_invert_m"] > pa_w["z2_invert_m"] + 1e-6:
                                pb_w["z1_invert_m"] = pa_w["z2_invert_m"]
                                changed = True
            if not changed:
                break

    # Initialize high-quality pressure mains (`water_supply`, `reclaimed_water`) at clean shallow cover depth
    # so GB 50289 hierarchy naturally places potable > reclaimed > foul sewers with minimal excavation!
    for wp in working_pipes:
        tier_w = _sanitary_quality_tier(wp["system_group"])
        if wp["pressure_pipe"] and tier_w is not None and tier_w >= 1:
            z_shallow = _max_allowable_invert(wp) - (0.05 if tier_w == 2 else 0.35)
            if math.hypot(wp["x2_m"] - wp["x1_m"], wp["y2_m"] - wp["y1_m"]) <= 1e-6:
                # Never collapse a pressurized riser to a zero-length main.
                continue
            if wp["z1_invert_m"] < z_shallow and wp["z2_invert_m"] < z_shallow:
                wp["z1_invert_m"] = z_shallow
                wp["z2_invert_m"] = z_shallow

    _propagate_slopes_and_manhole_continuity()

    id_to_wp = {wp["id"]: wp for wp in working_pipes}

    def _shift_pipe_down(wp: dict[str, Any], delta_down: float) -> None:
        if delta_down <= 0.0:
            return
        if wp["pressure_pipe"] and "parent_pipe_id" in wp:
            parent_id = wp["parent_pipe_id"]
            for sib in working_pipes:
                if sib.get("parent_pipe_id") == parent_id or sib["id"] == parent_id:
                    sib["z1_invert_m"] -= delta_down
                    sib["z2_invert_m"] -= delta_down
        else:
            wp["z1_invert_m"] -= delta_down
            wp["z2_invert_m"] -= delta_down

    def _shift_pipe_up_within_cover(wp: dict[str, Any], delta_up: float) -> float:
        """Raise high-tier clean pressurized pipe (`water_supply` / `reclaimed_water`) up to `_max_allowable_invert`."""
        tier_up = _sanitary_quality_tier(str(wp.get("system_group", "")))
        if delta_up <= 0.0 or not wp["pressure_pipe"] or tier_up is None or tier_up < 1:
            return 0.0
        group_wps = (
            [sib for sib in working_pipes if sib.get("parent_pipe_id") == wp["parent_pipe_id"] or sib["id"] == wp["parent_pipe_id"]]
            if "parent_pipe_id" in wp
            else [wp]
        )
        headroom = min(_max_allowable_invert(g) - max(g["z1_invert_m"], g["z2_invert_m"]) for g in group_wps)
        gain = max(0.0, min(delta_up, headroom))
        if gain > 1e-6:
            for g in group_wps:
                g["z1_invert_m"] += gain
                g["z2_invert_m"] += gain
        return gain

    def _vertical_extent(wp_item: Mapping[str, Any], xm: float, ym: float) -> tuple[float, float, float]:
        """Return the center and outer Z bounds at the crossing, including flat-ended risers."""
        dx = wp_item["x2_m"] - wp_item["x1_m"]
        dy = wp_item["y2_m"] - wp_item["y1_m"]
        length_sq = dx * dx + dy * dy
        if length_sq <= 1e-12:
            bottom, top = sorted((wp_item["z1_invert_m"], wp_item["z2_invert_m"]))
            return 0.5 * (bottom + top), bottom, top
        t = ((xm - wp_item["x1_m"]) * dx + (ym - wp_item["y1_m"]) * dy) / length_sq
        _, _, center, bottom, top = _pipe_point_3d(wp_item, max(0.0, min(1.0, t)))
        return center, bottom, top

    for _iter in range(16):
        cur_aud = audit_yard_piping_clashes(
            working_pipes,
            tanks=tanks_raw,
            min_vertical_clearance_m=min_v_clear,
            min_horizontal_clearance_m=min_h_clear,
            min_gravity_slope_permille=min_slope,
            ground_elevation_m=ground_m,
            min_cover_depth_m=min_cover,
        )
        if cur_aud["clash_count"] == 0:
            break

        adjusted_any = False
        for xrec in cur_aud["crossings"]:
            if xrec.get("ok"):
                continue
            p_ids = xrec.get("pipes", ())
            if len(p_ids) != 2 or p_ids[0] not in id_to_wp or p_ids[1] not in id_to_wp:
                continue
            wpa = id_to_wp[p_ids[0]]
            wpb = id_to_wp[p_ids[1]]
            # Skip purely horizontal parallel-trench failures that already satisfy vertical clearance & GB 50289
            ta_tier = _sanitary_quality_tier(wpa["system_group"])
            tb_tier = _sanitary_quality_tier(wpb["system_group"])
            same_or_neutral_tier = ta_tier is None or tb_tier is None or ta_tier == tb_tier
            if (
                xrec.get("kind") in {"collinear_overlap", "skew_proximity"}
                and float(xrec.get("outer_wall_clear_m", 0.0)) >= min_v_clear - 1e-6
                and float(xrec.get("vertical_clear_m", 0.0)) >= min_v_clear - 1e-6
                and same_or_neutral_tier
            ):
                continue

            xm_c, ym_c = float(xrec["x_m"]), float(xrec["y_m"])
            zca, zba, zta = _vertical_extent(wpa, xm_c, ym_c)
            zcb, zbb, ztb = _vertical_extent(wpb, xm_c, ym_c)
            if ta_tier is not None and tb_tier is not None and ta_tier != tb_tier:
                upper_wp, u_bot = (wpa, zba) if ta_tier > tb_tier else (wpb, zbb)
                lower_wp, l_top = (wpb, ztb) if ta_tier > tb_tier else (wpa, zta)
            elif wpa["pressure_pipe"] != wpb["pressure_pipe"]:
                # Keep gravity trunk undisturbed when possible; route pressure main below (or above if headroom allows)
                grav_wp, g_bot, g_top = (wpa, zba, zta) if not wpa["pressure_pipe"] else (wpb, zbb, ztb)
                press_wp, p_bot, p_top = (wpb, zbb, ztb) if not wpa["pressure_pipe"] else (wpa, zba, zta)
                need_above = (g_top + v_margin) - p_bot
                if p_bot >= g_bot and _max_allowable_invert(press_wp) - max(press_wp["z1_invert_m"], press_wp["z2_invert_m"]) >= need_above:
                    upper_wp, u_bot = press_wp, p_bot
                    lower_wp, l_top = grav_wp, g_top
                else:
                    upper_wp, u_bot = grav_wp, g_bot
                    lower_wp, l_top = press_wp, p_top
            else:
                upper_wp, u_bot = (wpa, zba) if zca >= zcb else (wpb, zbb)
                lower_wp, l_top = (wpb, ztb) if zca >= zcb else (wpa, zta)

            deficit = l_top - (u_bot - v_margin)
            if deficit > 1e-5:
                lifted = _shift_pipe_up_within_cover(upper_wp, deficit)
                rem_def = deficit - lifted
                if rem_def > 1e-5:
                    _shift_pipe_down(lower_wp, rem_def)
                adjusted_any = True

        _propagate_slopes_and_manhole_continuity()
        if not adjusted_any:
            break

    def _excavation_proxy_m2(pipe_list: Sequence[Mapping[str, Any]]) -> float:
        tot_ex = 0.0
        for p_item in pipe_list:
            hl = math.hypot(float(p_item["x2_m"]) - float(p_item["x1_m"]), float(p_item["y2_m"]) - float(p_item["y1_m"]))
            if hl <= 1e-6:
                continue
            z_mid = 0.5 * (float(p_item["z1_invert_m"]) + float(p_item["z2_invert_m"]))
            tot_ex += hl * max(0.0, ground_m - z_mid)
        return round(tot_ex, 4)

    heuristic_proxy_m2 = _excavation_proxy_m2(working_pipes)
    lp_opt_report: dict[str, Any] | None = None
    if use_lp_solver:
        lp_opt_report = solve_wwtp_gravity_inverts_lp(
            {
                **cfg,
                "ground_elevation_m": ground_m,
                "min_cover_depth_m": min_cover,
                "min_vertical_clearance_m": min_v_clear,
                "min_horizontal_clearance_m": min_h_clear,
                "min_gravity_slope_permille": min_slope,
                "tanks": tanks_raw,
                "pipes": [dict(wp) for wp in working_pipes],
            }
        )
        if lp_opt_report.get("status") == "passed":
            # LP can transfer a fixed endpoint to a new transition segment.
            # Use the solved records, including the updated endpoint constraints.
            working_pipes = lp_opt_report["optimized_pipes"]

    resolved_pipes_clean: list[dict[str, Any]] = []
    regraded_pipe_ids: list[str] = []
    for wp in working_pipes:
        z_pair_old = orig_z_snapshot.get(wp["id"])
        if z_pair_old is not None and (
            abs(wp["z1_invert_m"] - z_pair_old[0]) > 1e-4 or abs(wp["z2_invert_m"] - z_pair_old[1]) > 1e-4
        ):
            root_id = str(wp.get("parent_pipe_id", wp["id"]))
            if root_id not in regraded_pipe_ids:
                regraded_pipe_ids.append(root_id)
        out_p = {
            "id": wp["id"],
            "system": wp["system"],
            "dn_mm": round(float(wp["dn_mm"]), 1) if float(wp["dn_mm"]) % 1 else int(wp["dn_mm"]),
            "pressure_pipe": bool(wp["pressure_pipe"]),
            "x1_m": float(wp["x1_m"]) if preserve_xy else round(float(wp["x1_m"]), 3),
            "y1_m": float(wp["y1_m"]) if preserve_xy else round(float(wp["y1_m"]), 3),
            "z1_invert_m": round(float(wp["z1_invert_m"]), 4),
            "x2_m": float(wp["x2_m"]) if preserve_xy else round(float(wp["x2_m"]), 3),
            "y2_m": float(wp["y2_m"]) if preserve_xy else round(float(wp["y2_m"]), 3),
            "z2_invert_m": round(float(wp["z2_invert_m"]), 4),
        }
        if wp.get("steel_casing"):
            out_p["steel_casing"] = True
        for field in endpoint_fields:
            for ep in (1, 2):
                key = f"{field}{ep}_m"
                if wp.get(key) is not None:
                    out_p[key] = wp[key]
        if wp.get("min_slope_permille") is not None:
            out_p["min_slope_permille"] = wp["min_slope_permille"]
        resolved_pipes_clean.append(out_p)

    final_proxy_m2 = _excavation_proxy_m2(resolved_pipes_clean)

    resolved_spec = {**audit_spec, "pipes": resolved_pipes_clean}
    # The cleaned segments omit connected_joints. Carry them as root endpoint
    # references so a split pipe's final leg is checked at its original outlet.
    retained_joints = _embedded_pipe_joints(raw_pipes) + _extract_shared_pipe_joints(raw_pipes)
    if retained_joints:
        declared = cfg.get("expected_joints") or cfg.get("expected_connections") or ()
        resolved_spec["expected_joints"] = [*declared, *(j for j in retained_joints if j not in declared)]
    final_audit = audit_wwtp_yard_piping_3d(resolved_spec)
    if lp_opt_report is not None:
        if lp_opt_report["passed"]:
            resolved_spec["lp_invert_solution"] = lp_opt_report
        else:
            # The fallback geometry is useful for inspection, but its elevations
            # are not the failed LP's schedule. Keep full diagnostics on the route.
            resolved_spec["lp_invert_solution"] = {
                key: lp_opt_report[key] for key in ("status", "passed", "message_zh") if key in lp_opt_report
            }
    route_passed = final_audit["passed"] and not _lp_solution_failed(resolved_spec.get("lp_invert_solution"))

    res_out: dict[str, Any] = {
        "status": "passed" if route_passed else "partial",
        "passed": route_passed,
        "elevation_solver": "lp" if use_lp_solver else "heuristic",
        "ground_elevation_m": ground_m,
        "elevation_datum": elevation_datum or ("相对标高" if abs(ground_m) < 1e-6 else "绝对高程"),
        "min_cover_depth_m": min_cover,
        "before_clash_count": initial_audit["clash_count"],
        "after_clash_count": final_audit["clash_count"],
        "excavation_proxy_m2": final_proxy_m2,
        "heuristic_excavation_proxy_m2": heuristic_proxy_m2,
        "rerouted_pipe_ids": rerouted_pipe_ids,
        "regraded_pipe_ids": regraded_pipe_ids,
        "added_bend_manhole_count": added_bend_manholes,
        "before_issues": initial_audit["issues"],
        "after_issues": final_audit["issues"],
        "resolved_pipes": resolved_pipes_clean,
        "resolved_spec": resolved_spec,
        "final_audit": final_audit,
    }
    if lp_opt_report is not None:
        res_out["lp_optimization"] = lp_opt_report
    return res_out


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
    visual_gate: bool = False,
    emit_redline_dxf_path: Path | str | None = None,
    emit_redline_png_path: Path | str | None = None,
) -> dict[str, Any]:
    """Generate an audited A3 WWTP yard piping plan DXF + manhole coordinate/invert schedule + clash report."""
    clean_stem = _validate_safe_wwtp_stem(stem)
    cfg = dict(spec or {})
    out_dir = Path(output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    ground_m, _, elevation_datum, _, _ = _resolve_wwtp_datum_and_defaults(cfg)
    tanks = list(cfg.get("tanks") if "tanks" in cfg and cfg["tanks"] is not None else DEFAULT_YARD_TANKS)
    # Use the same datum, cover limit and joint references as the standalone audit.
    clash_audit = audit_wwtp_yard_piping_3d(cfg, tanks=tanks)
    lp_solution = cfg.get("lp_invert_solution")
    lp_failed = _lp_solution_failed(lp_solution)
    yard_status = "failed" if lp_failed else clash_audit["status"]
    if lp_failed:
        # Zero geometric clashes can coexist with infeasible design constraints.
        clash_audit["invert_optimization_status"] = lp_solution.get("status", "failed")
        clash_audit["bundle_status"] = "failed"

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

    placed_label_boxes: list[tuple[float, float, float, float]] = [
        (vp_x0, vp_y1 - 12.5, vp_x0 + 98.0, vp_y1),
    ]

    def _est_txt_width(txt_s: str, h_s: float) -> float:
        return max(h_s, sum(0.95 if ord(c) >= 0x2E80 else 0.56 for c in txt_s) * h_s)

    def _place_non_overlapping_plan_label(
        txt_s: str,
        pref_x: float,
        pref_y: float,
        h_s: float,
        *,
        layer: str = "TEXT",
        offsets: Sequence[tuple[float, float]] = (
            (0.0, 0.0),
            (0.0, -4.6),
            (0.0, 3.8),
            (-5.0, -4.6),
            (4.5, 3.8),
            (-6.5, 4.2),
            (4.5, -5.8),
            (0.0, -7.8),
            (0.0, 6.8),
        ),
    ) -> None:
        tw_s = _est_txt_width(txt_s, h_s)
        best_xy = (pref_x, pref_y)
        best_ov = float("inf")
        for dx_o, dy_o in offsets:
            cx_l = min(vp_x1 - 1.5 - tw_s, max(vp_x0 + 1.5, pref_x + dx_o))
            cy_l = min(vp_y1 - 13.2 - h_s, max(vp_y0 + 1.5, pref_y + dy_o))
            cbox = (cx_l, cy_l, cx_l + tw_s, cy_l + h_s)
            ov = 0.0
            for ob in placed_label_boxes:
                ow = min(cbox[2] + 0.35, ob[2]) - max(cbox[0] - 0.35, ob[0])
                oh = min(cbox[3] + 0.35, ob[3]) - max(cbox[1] - 0.35, ob[1])
                if ow > 0.0 and oh > 0.0:
                    ov += ow * oh
            if ov <= 1e-6:
                best_xy = (cx_l, cy_l)
                best_ov = 0.0
                break
            if ov < best_ov:
                best_ov = ov
                best_xy = (cx_l, cy_l)
        fx_l, fy_l = best_xy
        placed_label_boxes.append((fx_l, fy_l, fx_l + tw_s, fy_l + h_s))
        msp.add_text(txt_s, dxfattribs={"layer": layer, "style": "ENV_ZH", "height": round(h_s, 2)}).set_placement((fx_l, fy_l))

    # Index only located findings. Never invent a point for a pipe-wide finding.
    located = [(i, issue) for i, issue in enumerate(clash_audit["issues"], 1)
               if issue.get("x_m") is not None and issue.get("y_m") is not None]
    if located:
        doc.layers.add("CLASH", color=1, lineweight=50)
        for i, issue in located:
            x, y = _to_sheet(issue["x_m"], issue["y_m"])
            marker = f"C{i:02d}"
            issue["marker"] = marker
            msp.add_circle((x, y), 2.6, dxfattribs={"layer": "CLASH"})
            placed_label_boxes.append((x - 2.6, y - 2.6, x + 2.6, y + 2.6))
            _place_non_overlapping_plan_label(marker, x + 3.5, y + 2.5, 2.1, layer="CLASH")

    for t_parsed in parsed_tanks:
        if t_parsed["shape"] == "circular":
            scx, scy = _to_sheet(t_parsed["cx_m"], t_parsed["cy_m"])
            sr = t_parsed["r_m"] * mm_per_m
            msp.add_circle((scx, scy), sr, dxfattribs={"layer": "TANK"})
            t_txt_h = min(2.3, max(1.3, min(sr * 0.45, (1.6 * sr) / max(len(t_parsed["name"]), 4))))
            _place_non_overlapping_plan_label(t_parsed["name"], scx - 0.55 * sr, scy - 0.35 * t_txt_h, t_txt_h)
        else:
            tx, ty = _to_sheet(t_parsed["x_m"], t_parsed["y_m"])
            tw = t_parsed["w_m"] * mm_per_m
            th = t_parsed["h_m"] * mm_per_m
            msp.add_lwpolyline(
                [(tx, ty), (tx + tw, ty), (tx + tw, ty + th), (tx, ty + th), (tx, ty)],
                dxfattribs={"layer": "TANK"},
            )
            t_txt_h = min(2.3, max(1.3, min(th * 0.26, (tw - 2.0) / max(len(t_parsed["name"]), 4))))
            _place_non_overlapping_plan_label(t_parsed["name"], tx + 1.0, ty + 0.36 * th, t_txt_h)

    mh_r = min(1.8, max(0.85, 0.9 * mm_per_m))
    for mh in clash_audit["manholes"]:
        mx, my = _to_sheet(mh["x_m"], mh["y_m"])
        msp.add_circle((mx, my), mh_r, dxfattribs={"layer": "MANHOLE"})
        _place_non_overlapping_plan_label(
            mh["id"],
            mx - 2.0,
            my + mh_r + 0.8,
            1.85,
            offsets=((0.0, 0.0), (2.5, 0.0), (-2.5, -2.0 * mh_r - 3.2), (2.5, -2.0 * mh_r - 3.2), (0.0, 2.8)),
        )

    for p in clash_audit["pipes"]:
        sx1, sy1 = _to_sheet(p["x1_m"], p["y1_m"])
        sx2, sy2 = _to_sheet(p["x2_m"], p["y2_m"])
        pl = "PIPE_SLUDGE" if "污泥" in p["system"] or "SL" in p["id"] else "PIPE_WW"
        msp.add_line((sx1, sy1), (sx2, sy2), dxfattribs={"layer": pl})
        mx, my = 0.5 * (sx1 + sx2), 0.5 * (sy1 + sy2)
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
        # A vertical run in the plan must not cut through its own annotation.
        if abs(sx2 - sx1) < 1e-6:
            label_x = mx + 2.5
            width = _est_txt_width(pipe_lbl, 1.75)
            if label_x + width >= vp_x1 - 1.5:
                label_x = mx - width - 2.5
        else:
            label_x = mx - 8.0
        _place_non_overlapping_plan_label(
            pipe_lbl,
            label_x,
            my - 3.4,
            1.75,
            offsets=((0.0, 0.0), (0.0, 5.2), (0.0, -3.2), (-6.0, 5.2), (5.0, -3.2), (0.0, 8.0), (0.0, -6.2)),
        )

    if located:
        msp.add_text(
            f"碰撞审查   共 {clash_audit['clash_count']} 项问题，图中已定位 {len(located)} 项。按 C 编号查阅审查报告。",
            dxfattribs={"layer": "CLASH", "style": "ENV_ZH", "height": 2.7},
        ).set_placement((34.0, 39.0))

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
            cell_txt = f"{mh['id']}   X={mh['x_m']:.2f}   Y={mh['y_m']:.2f}   Z底={mh['min_invert_m']:.3f}m"
        else:
            cell_txt = f"{mh['id']} ({mh['x_m']:.2f},{mh['y_m']:.2f}) {mh['min_invert_m']:.3f}"
        cell_height = min(row_txt_h, (col_w - 3.2) / _est_txt_width(cell_txt, 1.0))
        msp.add_text(
            cell_txt,
            dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": round(cell_height, 2)},
        ).set_placement((cx0 + 1.6, ry + 0.26 * rh))

    title = str(cfg.get("title", "污水处理厂厂区总平管综布置图"))
    drawing_no = str(cfg.get("drawing_no", "ENV-YARD-01"))
    if "CAD_TITLEBLOCK" not in doc.appids:
        doc.appids.add("CAD_TITLEBLOCK")
    msp.add_lwpolyline([(270, 10), (410, 10), (410, 46), (270, 46), (270, 10)], dxfattribs={"layer": "FRAME"})
    msp.add_line((270, 25), (410, 25), dxfattribs={"layer": "FRAME"})
    t_tb1 = msp.add_text(title, dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 3.4})
    t_tb1.set_placement((275, 30))
    t_tb1.set_xdata("CAD_TITLEBLOCK", [(1000, "TB_FIELD")])
    t_tb2 = msp.add_text(
        f"图号: {drawing_no}  比例: {scale_label}  核验: {yard_status}",
        dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 2.4},
    )
    t_tb2.set_placement((275, 15))
    t_tb2.set_xdata("CAD_TITLEBLOCK", [(1000, "TB_FIELD")])

    dxf_path = (out_dir / f"{clean_stem}.dxf").resolve()
    audit_path = (out_dir / f"{clean_stem}-clash-audit.json").resolve()
    dxf_path.relative_to(out_dir)
    audit_path.relative_to(out_dir)
    save_dxf(doc, dxf_path)
    audit_path.write_text(json.dumps(clash_audit, ensure_ascii=False, indent=2), encoding="utf-8")
    reopened = ezdxf.readfile(dxf_path)
    auditor = reopened.audit()

    vg_report: dict[str, Any] | None = None
    if visual_gate or bool(cfg.get("visual_gate")) or emit_redline_dxf_path is not None or emit_redline_png_path is not None:
        from cad_skill_core.inspection.visual_gate import run_visual_containment_gate

        vg_report = run_visual_containment_gate(
            dxf_path,
            emit_redline_dxf_path=emit_redline_dxf_path,
            emit_redline_png_path=emit_redline_png_path,
        )

    bundle_passed = (
        (yard_status == "passed")
        and (len(auditor.errors) == 0)
        and (vg_report is None or vg_report["status"] == "passed")
    )
    out_yard: dict[str, Any] = {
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
        "drawing_time_plan": drawing_plan(reopened),
        "clash_audit_path": str(audit_path),
        "clash_audit": clash_audit,
        "audit_error_count": len(auditor.errors),
    }
    if lp_failed:
        out_yard["lp_invert_solution"] = lp_solution
    if vg_report is not None:
        out_yard["visual_gate"] = vg_report
    return out_yard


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

    if "CAD_TITLEBLOCK" not in doc.appids:
        doc.appids.add("CAD_TITLEBLOCK")
    msp.add_lwpolyline([(270, 10), (410, 10), (410, 46), (270, 46), (270, 10)], dxfattribs={"layer": "FRAME"})
    msp.add_line((270, 25), (410, 25), dxfattribs={"layer": "FRAME"})
    vt1 = msp.add_text(f"DN{dn_val} 标准阀门井平剖面大样图", dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 3.4})
    vt1.set_placement((275, 30))
    vt1.set_xdata("CAD_TITLEBLOCK", [(1000, "TB_FIELD")])
    vt2 = msp.add_text(f"图号: {drawing_no}   比例: {scale_label}", dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 2.7})
    vt2.set_placement((275, 15))
    vt2.set_xdata("CAD_TITLEBLOCK", [(1000, "TB_FIELD")])

    plan_bbox = [round(px - wt - stub_mm, 2), round(py - wt, 2), round(px + pw + wt + stub_mm, 2), round(py + ph + wt, 2)]
    sec_bbox = [round(sx - wt - stub_mm, 2), round(sy - wt, 2), round(sx + pw + wt + stub_mm, 2), round(sy + sh + wt, 2)]

    save_dxf(doc, out_path)
    reopened = ezdxf.readfile(out_path)
    auditor = reopened.audit()
    return {
        "status": "passed" if len(auditor.errors) == 0 else "failed",
        "dxf_path": str(out_path),
        "drawing_time_plan": drawing_plan(reopened),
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


def _forward_villemonte_weir_flow_and_derivs(
    h1: float,
    h2: float,
    crest: float,
    b_weir: float,
) -> tuple[float, float, float]:
    """C^1-regularized Villemonte submerged weir discharge `(q, dq_dh1, dq_dh2)` for `h1 >= h2`.

    Uses adaptive `eps_reg = min(2e-4, 0.25 * head1)` so BOTH standard heads and near-crest micro-heads
    (`0 < head1 <= 2e-4`) have bounded, smooth derivatives with zero singularity as `h2 -> h1^-`!
    """
    head1 = h1 - crest
    if head1 <= 1e-9:
        return 0.0, 0.0, 0.0
    sqrt_h1 = math.sqrt(head1)
    q_free = 1.70 * b_weir * head1 * sqrt_h1
    dq_free_dh1 = 2.55 * b_weir * sqrt_h1
    head2 = h2 - crest
    if head2 <= 0.0:
        return q_free, dq_free_dh1, 0.0
    dh = h1 - h2
    if dh <= 0.0:
        return 0.0, 0.0, 0.0

    eps_reg = min(2.0e-4, 0.25 * head1)
    if dh < eps_reg:
        head2_ref = head1 - eps_reg
        sr_ref = min(0.999999, max(0.0, head2_ref / head1))
        one_m_sr = max(1e-12, 1.0 - sr_ref * math.sqrt(sr_ref))
        f_ref = one_m_sr**0.385
        q_ref = q_free * f_ref
        # Exact slope w.r.t. (-h2) at dh = eps_reg:
        m1 = q_free * 0.385 * (one_m_sr**-0.615) * 1.5 * math.sqrt(sr_ref) * (eps_reg / head1)
        m0 = max(m1, 2.0 * q_ref - m1)
        u = dh / eps_reg
        q_val = u * (m0 + (q_ref - m0) * u)
        dq_ddh = (m0 + 2.0 * (q_ref - m0) * u) / eps_reg
        return q_val, dq_ddh + dq_free_dh1 * (q_val / max(q_free, 1e-18)), -dq_ddh

    sr = min(0.999999, max(0.0, head2 / head1))
    sqrt_sr = math.sqrt(sr)
    one_m = max(1e-12, 1.0 - sr * sqrt_sr)
    f_sub = one_m**0.385
    q_val = q_free * f_sub
    df_dsr = -0.385 * (one_m**-0.615) * 1.5 * sqrt_sr
    dq_dh2 = q_free * df_dsr / head1
    dq_dh1 = dq_free_dh1 * f_sub + q_free * df_dsr * (-head2 / (head1 * head1))
    return q_val, max(0.0, dq_dh1), min(0.0, dq_dh2)


def _forward_villemonte_weir_flow(h1: float, h2: float, crest: float, b_weir: float) -> float:
    """Smoothly regularized Villemonte submerged weir discharge (`h1 >= h2`), exact for `h1 - h2 >= 0.2 mm`."""
    return _forward_villemonte_weir_flow_and_derivs(h1, h2, crest, b_weir)[0]


def _bidirectional_weir_flow_and_derivs(
    h_up: float,
    h_down: float,
    crest: float,
    b_weir: float,
    *,
    flap_gate: bool = False,
) -> tuple[float, float, float]:
    """Return `(q, dq_dh_up, dq_dh_down)` across a bidirectional or flap-gated weir."""
    if h_up >= h_down:
        return _forward_villemonte_weir_flow_and_derivs(h_up, h_down, crest, b_weir)
    if flap_gate:
        return 0.0, 0.0, 0.0
    q_rev, dq_dhd, dq_dhu = _forward_villemonte_weir_flow_and_derivs(h_down, h_up, crest, b_weir)
    return -q_rev, -dq_dhu, -dq_dhd


def _bidirectional_weir_flow(
    h_up: float,
    h_down: float,
    crest: float,
    b_weir: float,
    *,
    flap_gate: bool = False,
) -> float:
    """Compute signed discharge (+forward downstream, -reverse tidal/backwater inflow) across a weir."""
    return _bidirectional_weir_flow_and_derivs(h_up, h_down, crest, b_weir, flap_gate=flap_gate)[0]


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
        if len(raw_tide_vals) == 1 or (max(raw_tide_vals) - min(raw_tide_vals) <= 1e-12):
            tide_series = [raw_tide_vals[0]] * n_steps
        else:
            # Always evaluate time-varying `receiving_stage_m` as a continuous piecewise-linear tide curve over
            # `[0, total_dur_min]` so changing `time_step_min` (`len == n_steps` vs `len != n_steps`) is 100% consistent!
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
    ovf_perims: list[float] = []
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
        # Honor exact user-provided positive `area_m2` and `weir_width_m` (NEVER silently clamp small wet wells!)
        areas.append(a_i)
        crests.append(c_i)
        top_walls.append(tw_i)
        b_weirs.append(bw_i)
        ovf_perims.append(float(b.get("overflow_perimeter_m", max(4.0 * bw_i, 2.0 * math.sqrt(a_i)))))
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

    def _eval_state_with_derivs(
        h_vec: Sequence[float],
        q_in_val: float,
        h_tail_val: float,
    ) -> tuple[list[float], list[float], list[float], list[float], list[float], list[float]]:
        """Return `(rates, qs, q_ovfs, dq_du, dq_dd, dq_ovf)` with analytic derivatives."""
        qs = [0.0] * n_b
        q_ovfs = [0.0] * n_b
        dq_du = [0.0] * n_b
        dq_dd = [0.0] * n_b
        dq_ovf = [0.0] * n_b
        for idx_b in range(n_b):
            hi = h_vec[idx_b]
            hd = h_vec[idx_b + 1] if idx_b + 1 < n_b else h_tail_val
            qi, dqu, dqd = _bidirectional_weir_flow_and_derivs(
                hi, hd, crests[idx_b], b_weirs[idx_b], flap_gate=basin_flaps[idx_b]
            )
            qs[idx_b] = qi
            dq_du[idx_b] = dqu
            dq_dd[idx_b] = dqd
            sur = hi - top_walls[idx_b]
            if sur > 0.0:
                sq_s = math.sqrt(sur)
                q_ovfs[idx_b] = 1.55 * ovf_perims[idx_b] * sur * sq_s
                dq_ovf[idx_b] = 2.325 * ovf_perims[idx_b] * sq_s
        rates = [0.0] * n_b
        for idx_b in range(n_b):
            q_up_i = q_in_val if idx_b == 0 else qs[idx_b - 1]
            rates[idx_b] = (q_up_i - qs[idx_b] - q_ovfs[idx_b]) / areas[idx_b]
        return rates, qs, q_ovfs, dq_du, dq_dd, dq_ovf

    def _solve_implicit(h_rhs_anchor: Sequence[float], alpha_dt: float, q_in_val: float, h_tail_val: float) -> list[float]:
        """Solve `h - h_rhs_anchor - alpha_dt * f(h) = 0` via analytic-Jacobian tridiagonal Newton-Raphson."""
        h_cur = list(h_rhs_anchor)
        lower = [0.0] * n_b
        diag = [1.0] * n_b
        upper = [0.0] * n_b
        for _ in range(16):
            f_rates, _, _, dq_du, dq_dd, dq_ovf = _eval_state_with_derivs(h_cur, q_in_val, h_tail_val)
            res = [h_cur[i] - h_rhs_anchor[i] - alpha_dt * f_rates[i] for i in range(n_b)]
            res_norm = max(abs(r) for r in res)
            if res_norm <= 1e-10:
                break

            for i in range(n_b):
                c_i = alpha_dt / areas[i]
                diag[i] = 1.0 + c_i * (dq_du[i] + dq_ovf[i] - (dq_dd[i - 1] if i > 0 else 0.0))
                lower[i] = (-c_i * dq_du[i - 1]) if i > 0 else 0.0
                upper[i] = (c_i * dq_dd[i]) if i + 1 < n_b else 0.0

            neg_res = [-r for r in res]
            delta = _solve_tridiagonal(lower, diag, upper, neg_res)
            step_max = max(abs(d) for d in delta)
            lam = 1.0
            accepted = False
            for _ in range(7):
                h_try = [h_cur[i] + lam * delta[i] for i in range(n_b)]
                f_try, _, _, _, _, _ = _eval_state_with_derivs(h_try, q_in_val, h_tail_val)
                res_try = max(abs(h_try[i] - h_rhs_anchor[i] - alpha_dt * f_try[i]) for i in range(n_b))
                if res_try < res_norm or res_try <= 1e-10:
                    h_cur = h_try
                    accepted = True
                    break
                lam *= 0.5
            if not accepted:
                h_cur = [h_cur[i] + lam * delta[i] for i in range(n_b)]
            if step_max * lam <= 1e-10:
                break
        return h_cur

    gamma = 2.0 - math.sqrt(2.0)  # TR-BDF2 L-stable stage ratio (~0.585786)
    w_bdf0 = ((1.0 - gamma) ** 2) / (gamma * (2.0 - gamma))
    w_bdf1 = 1.0 / (gamma * (2.0 - gamma))
    w_bdfa = (1.0 - gamma) / (2.0 - gamma)
    # Exact TR-BDF2 stage quadrature weights (`w_q0 + w_q1 + w_q2 == 1.0`)
    w_q0 = 0.5 / (2.0 - gamma)
    w_q1 = 0.5 / (2.0 - gamma)
    w_q2 = (1.0 - gamma) / (2.0 - gamma)
    min_sub_dt = max(0.05, dt_s / 2400.0)
    max_sub_dt_cap = 180.0 if not use_continuous_tide else min(120.0, max(15.0, total_dur_min * 60.0 / 60.0))

    elapsed_before_s = 0.0
    peak_tide_seen = max(tide_series)
    initial_levels_snapshot = list(levels)
    net_outfall_vol_m3 = 0.0
    for step_k in range(n_steps):
        q_plant_in = inflow_series[step_k]
        h_tail_step = tide_series[step_k]
        step_dt_s = step_dt_mins[step_k] * 60.0
        t_in_step = 0.0

        while t_in_step < step_dt_s - 1e-9:
            t_rem = step_dt_s - t_in_step
            h_tail_0 = _eval_tide_fn((elapsed_before_s + t_in_step) / 60.0) if use_continuous_tide else h_tail_step
            f_n, qs_n, qovf_n, dq_du_n, dq_dd_n, dq_ovf_n = _eval_state_with_derivs(levels, q_plant_in, h_tail_0)
            lam_max = 0.0
            for ib in range(n_b):
                lam_max = max(lam_max, (dq_du_n[ib] + dq_ovf_n[ib]) / areas[ib])
                if ib + 1 < n_b:
                    lam_max = max(lam_max, abs(dq_dd_n[ib]) / areas[ib + 1])
            v_max = max((abs(v) for v in f_n), default=0.0)
            # L-stable TR-BDF2 with Stage-1 Crank-Nicolson positivity (`0.5*gamma*lam*dt < 1`)
            acc_dt = 2.2 / max(lam_max, 1e-6) if v_max > 1e-4 else max_sub_dt_cap
            dh_dt = 0.06 / max(v_max, 1e-6)
            sub_dt = min(t_rem, max_sub_dt_cap, max(min_sub_dt, min(acc_dt, dh_dt)))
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

            _, qs_mid, qovf_mid, _, _, _ = _eval_state_with_derivs(h_stage1, q_plant_in, h_tail_1)
            _, qs_end, qovf_end, _, _, _ = _eval_state_with_derivs(h_next, q_plant_in, h_tail_2)

            t_in_step += sub_dt
            total_sub_steps += 1
            t_elapsed_min = (elapsed_before_s + t_in_step) / 60.0

            for i in range(n_b):
                q_rep = w_q0 * qs_n[i] + w_q1 * qs_mid[i] + w_q2 * qs_end[i]
                if i == n_b - 1:
                    net_outfall_vol_m3 += q_rep * sub_dt
                if q_rep < -1e-9:
                    backflow_vols[i] += (-q_rep) * sub_dt
                min_q = min(qs_n[i], qs_mid[i], qs_end[i])
                if min_q < -1e-9:
                    peak_backflows[i] = max(peak_backflows[i], -min_q)

                peak_levels[i] = max(peak_levels[i], h_stage1[i], h_next[i])
                q_ovf_rep = w_q0 * qovf_n[i] + w_q1 * qovf_mid[i] + w_q2 * qovf_end[i]
                if q_ovf_rep > 1e-12 or h_next[i] > top_walls[i] + 1e-6:
                    ov_vol = max(0.0, q_ovf_rep * sub_dt)
                    overflow_vols[i] += ov_vol
                    surcharge_m = max(0.0, max(h_stage1[i], h_next[i]) - top_walls[i])
                    if first_overflow is None and surcharge_m > 1e-5:
                        first_overflow = {
                            "basin_id": str(raw_basins[i]["id"]),
                            "basin_name": str(raw_basins[i]["name"]),
                            "time_min": round(t_elapsed_min, 2),
                            "water_level_m": round(max(h_stage1[i], h_next[i]), 3),
                            "top_wall_m": round(top_walls[i], 3),
                            "surcharge_depth_m": round(surcharge_m, 3),
                            "backflow_induced": bool(min_q < -1e-6),
                        }

            levels = h_next

        elapsed_before_s += step_dt_s
        for i in range(n_b):
            step_level_history[i].append(round(levels[i], 5))

    basin_results: list[dict[str, Any]] = []
    freeboard_warnings: list[dict[str, Any]] = []
    for i, b in enumerate(raw_basins):
        top_w = top_walls[i]
        min_fb = top_w - peak_levels[i]
        is_overflowed = overflow_vols[i] > 1e-6 or min_fb < -1e-5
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

    # Report net external tidal/river backwater entering across the outfall weir (`backflow_vols[-1]`)
    # without double-counting internal cascade propagation (`internal_backflow_volume_m3`)!
    external_backflow_vol = backflow_vols[-1] if backflow_vols else 0.0
    internal_backflow_vol = sum(backflow_vols[:-1]) if len(backflow_vols) > 1 else 0.0
    total_backflow_vol = external_backflow_vol if external_backflow_vol > 1e-6 else max(backflow_vols, default=0.0)
    max_backflow_rate = peak_backflows[-1] if (peak_backflows and peak_backflows[-1] > 1e-6) else max(peak_backflows, default=0.0)
    total_inflow_vol_m3 = sum(q_k * (dt_m * 60.0) for q_k, dt_m in zip(inflow_series, step_dt_mins))
    total_overflow_vol_m3 = sum(overflow_vols)
    delta_storage_vol_m3 = sum(areas[i] * (levels[i] - initial_levels_snapshot[i]) for i in range(n_b))
    mass_balance_error_m3 = abs(total_inflow_vol_m3 - (delta_storage_vol_m3 + net_outfall_vol_m3 + total_overflow_vol_m3))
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
        "total_outfall_volume_m3": round(net_outfall_vol_m3, 3),
        "total_overflow_volume_m3": round(total_overflow_vol_m3, 3),
        "mass_balance_error_m3": round(mass_balance_error_m3, 6),
        "sub_step_count": total_sub_steps,
        "flap_gate": default_flap,
        "min_required_freeboard_m": round(req_freeboard, 3),
        "freeboard_ok": not has_fb_warn,
        "freeboard_warning": has_fb_warn,
        "freeboard_warnings": freeboard_warnings,
        "backflow_detected": total_backflow_vol > 1e-6,
        "total_backflow_volume_m3": round(total_backflow_vol, 2),
        "external_backflow_volume_m3": round(external_backflow_vol, 2),
        "internal_backflow_volume_m3": round(internal_backflow_vol, 2),
        "peak_backflow_m3_s": round(max_backflow_rate, 4),
        "peak_inflow_m3_s": round(max(inflow_series), 3),
        "peak_receiving_stage_m": round(peak_tide_seen, 3),
        "inflow_m3_s": [round(q, 5) for q in inflow_series],
        "receiving_stage_m": [round(h, 4) for h in tide_series[:n_steps]],
        "first_overflow": first_overflow,
        "basins": basin_results,
    }


simulate_storm_detention_routing = simulate_wwtp_dynamic_storm_routing


def _gb50014_min_slope_permille(dn_mm: float, *, system_group: str = "wastewater") -> float:
    """Return GB 50014 §4.2.10 minimum design pipe slope (‰) by nominal diameter `DN`."""
    is_storm = system_group == "storm"
    if dn_mm <= 200.0:
        return 3.0 if is_storm else 4.0
    if dn_mm <= 300.0:
        return 2.0 if is_storm else 3.0
    if dn_mm <= 400.0:
        return 1.5 if is_storm else 2.0
    if dn_mm <= 500.0:
        return 1.2 if is_storm else 1.5
    if dn_mm <= 600.0:
        return 1.0 if is_storm else 1.2
    if dn_mm <= 800.0:
        return 0.8 if is_storm else 1.0
    if dn_mm <= 1000.0:
        return 0.8
    return 0.6


def _pivot_short_tableau_numpy(
    np_mod: Any,
    tab: Any,
    basis_arr: Any,
    nonbasis_arr: Any,
    c_orig_arr: Any,
    *,
    force_bland: bool,
    budget: int,
    tol: float = 1e-10,
) -> tuple[list[float] | None, float, int, bool]:
    """In-place C-contiguous Short (Tucker) Tableau Dual-Simplex kernel (`shape=(p+1, n+1)`).

    Algebraically 100% pivot-isomorphic to the `(p+1, n+p+1)` full tableau (basic columns have `0`
    in non-pivot rows and `+1` in the pivot row, so only nonbasic columns `0..n-1` can be `< -1e-11`),
    while shrinking memory footprint by `(n+p+1)/(n+1)` (~5.6x on 60-pipe grids) and executing rank-1
    row updates via BLAS / C-contiguous `np.outer`.
    """
    p = int(basis_arr.shape[0])
    n = int(nonbasis_arr.shape[0])
    use_bland = force_bland or (p <= 48)
    degen_streak = 0
    seen_bases: set[bytes] = set()
    pivots = 0
    work_mat = np_mod.empty_like(tab) if (p + 1) * (n + 1) >= 4096 else None

    while pivots < budget:
        rhs = tab[:p, n]
        r_min = int(np_mod.argmin(rhs))
        min_rhs = float(rhs[r_min])
        if min_rhs >= -tol:
            y_arr = np_mod.zeros(n, dtype=np_mod.float64)
            b_mask = basis_arr < n
            if np_mod.any(b_mask):
                y_arr[basis_arr[b_mask]] = np_mod.maximum(0.0, rhs[b_mask])
            obj = float(np_mod.dot(c_orig_arr, y_arr))
            return y_arr.tolist(), obj, pivots, False

        if degen_streak >= 2:
            b_sig = basis_arr.tobytes()
            if b_sig in seen_bases:
                if not use_bland:
                    use_bland = True
                    seen_bases.clear()
                else:
                    return None, float("inf"), pivots, True
            seen_bases.add(b_sig)

        if use_bland:
            infeas_idx = np_mod.flatnonzero(rhs < -tol)
            r = int(infeas_idx[int(np_mod.argmin(basis_arr[infeas_idx]))])
        else:
            r = r_min

        row_r = tab[r, :n]
        neg_cols = np_mod.flatnonzero(row_r < -1e-11)
        if neg_cols.size == 0:
            return None, float("inf"), pivots, False

        red_costs = np_mod.maximum(0.0, tab[p, neg_cols])
        ratios = red_costs / (-row_r[neg_cols])
        min_rat = float(np_mod.min(ratios))
        tie_mask = ratios <= (min_rat + 1e-12)
        cand_qs = neg_cols[tie_mask]
        if cand_qs.size == 1:
            best_q = int(cand_qs[0])
        else:
            best_q = int(cand_qs[int(np_mod.argmin(nonbasis_arr[cand_qs]))])

        if min_rat <= 1e-11:
            degen_streak += 1
            if degen_streak >= 1:
                use_bland = True
        else:
            if degen_streak >= 2:
                seen_bases.clear()
            degen_streak = 0

        inv_piv = 1.0 / float(tab[r, best_q])
        col_vec = tab[:, best_q].copy()
        col_vec[r] = 0.0
        tab[:, best_q] = 0.0
        tab[r, :] *= inv_piv
        tab[r, best_q] = inv_piv

        nz_rows = np_mod.flatnonzero(np_mod.abs(col_vec) > 1e-15)
        if nz_rows.size > 0:
            if work_mat is not None and nz_rows.size * 3 >= (p + 1):
                np_mod.outer(col_vec, tab[r, :], out=work_mat)
                tab -= work_mat
            else:
                tab[nz_rows, :] -= np_mod.outer(col_vec[nz_rows], tab[r, :])

        rc_slice = tab[p, :n]
        tiny_neg = (rc_slice < 0.0) & (rc_slice > -1e-9)
        if np_mod.any(tiny_neg):
            rc_slice[tiny_neg] = 0.0

        enter_var = int(nonbasis_arr[best_q])
        leave_var = int(basis_arr[r])
        basis_arr[r] = enter_var
        nonbasis_arr[best_q] = leave_var
        pivots += 1

    return None, float("inf"), pivots, True


def _solve_short_tableau_with_state_numpy(
    np_mod: Any,
    c_vec: Sequence[float],
    a_ub: Any,
    b_ub: Sequence[float],
    *,
    max_pivots: int = 2500,
    tol: float = 1e-10,
) -> tuple[list[float] | None, float, int, tuple[Any, Any, Any] | None]:
    """Solve `min c^T y` (`A_ub y <= b_ub, y >= 0, c >= 0`) and return warm-startable `(tab, basis, nonbasis)`."""
    n = len(c_vec)
    p = len(b_ub)
    if n == 0:
        return [], 0.0, 0, None
    c_orig_arr = np_mod.maximum(0.0, np_mod.asarray(c_vec, dtype=np_mod.float64))
    if p == 0:
        tab0 = np_mod.zeros((1, n + 1), dtype=np_mod.float64)
        tab0[0, :n] = c_orig_arr
        return [0.0] * n, 0.0, 0, (tab0, np_mod.empty(0, dtype=np_mod.int64), np_mod.arange(n, dtype=np_mod.int64))

    a_arr = np_mod.asarray(a_ub, dtype=np_mod.float64)
    b_arr = np_mod.asarray(b_ub, dtype=np_mod.float64)

    def _build_and_run(cost_arr: Any, force_bland: bool, budget: int) -> tuple[list[float] | None, float, int, bool, Any, Any, Any]:
        tab = np_mod.empty((p + 1, n + 1), dtype=np_mod.float64)
        tab[:p, :n] = a_arr
        tab[:p, n] = b_arr
        tab[p, :n] = cost_arr
        tab[p, n] = 0.0
        basis_arr = np_mod.arange(n, n + p, dtype=np_mod.int64)
        nonbasis_arr = np_mod.arange(0, n, dtype=np_mod.int64)
        y_s, obj_s, piv_s, stalled = _pivot_short_tableau_numpy(
            np_mod,
            tab,
            basis_arr,
            nonbasis_arr,
            c_orig_arr,
            force_bland=force_bland,
            budget=budget,
            tol=tol,
        )
        return y_s, obj_s, piv_s, stalled, tab, basis_arr, nonbasis_arr

    y_s, obj_s, piv_s, stalled, tab_s, bas_s, nbas_s = _build_and_run(
        c_orig_arr, force_bland=(p <= 48), budget=max_pivots
    )
    if not stalled:
        return y_s, obj_s, piv_s, ((tab_s, bas_s, nbas_s) if y_s is not None else None)

    j_idx = np_mod.arange(1, n + 1, dtype=np_mod.float64)
    c_pert = c_orig_arr + 1.0e-8 * (1.0 + 0.137 * (j_idx / float(n + 1)))
    y_p, obj_p, piv_p, _, tab_p, bas_p, nbas_p = _build_and_run(
        c_pert, force_bland=True, budget=max(max_pivots, 600)
    )
    # Restore unperturbed reduced costs in state? If perturbed, skip warm-start propagation (`None`) so children stay exact.
    return y_p, obj_p, piv_s + piv_p, None


def _warm_start_short_tableau_numpy(
    np_mod: Any,
    parent_state: tuple[Any, Any, Any],
    extra_sparse_rows: Sequence[tuple[Sequence[tuple[int, float]], float]],
    c_orig_arr: Any,
    *,
    max_pivots: int = 2500,
    tol: float = 1e-10,
) -> tuple[list[float] | None, float, int, tuple[Any, Any, Any] | None, bool]:
    """Append `k` child branching constraints to a parent's optimal dual-feasible short tableau and re-optimize."""
    par_tab, par_basis, par_nonbasis = parent_state
    p_par = int(par_basis.shape[0])
    n = int(par_nonbasis.shape[0])
    k_new = len(extra_sparse_rows)
    if k_new == 0:
        rhs_p = par_tab[:p_par, n]
        y_arr = np_mod.zeros(n, dtype=np_mod.float64)
        b_mask = par_basis < n
        if np_mod.any(b_mask):
            y_arr[par_basis[b_mask]] = np_mod.maximum(0.0, rhs_p[b_mask])
        return y_arr.tolist(), float(np_mod.dot(c_orig_arr, y_arr)), 0, parent_state, False

    nb_col_of_y = np_mod.full(n, -1, dtype=np_mod.int64)
    nb_is_y = par_nonbasis < n
    if np_mod.any(nb_is_y):
        nb_col_of_y[par_nonbasis[nb_is_y]] = np_mod.flatnonzero(nb_is_y)

    b_row_of_y = np_mod.full(n, -1, dtype=np_mod.int64)
    b_is_y = par_basis < n
    if np_mod.any(b_is_y):
        b_row_of_y[par_basis[b_is_y]] = np_mod.flatnonzero(b_is_y)

    p_tot = p_par + k_new
    ch_tab = np_mod.empty((p_tot + 1, n + 1), dtype=np_mod.float64)
    ch_tab[:p_par, :] = par_tab[:p_par, :]
    ch_tab[p_par:p_tot, :] = 0.0
    ch_tab[p_tot, :] = par_tab[p_par, :]

    for idx_r, (terms_y, b_val) in enumerate(extra_sparse_rows):
        r_new = p_par + idx_r
        rhs_v = float(b_val)
        for v_loc, a_val in terms_y:
            qc = int(nb_col_of_y[v_loc])
            if qc >= 0:
                ch_tab[r_new, qc] += a_val
            else:
                rb = int(b_row_of_y[v_loc])
                if rb >= 0:
                    ch_tab[r_new, :n] -= a_val * par_tab[rb, :n]
                    rhs_v -= a_val * float(par_tab[rb, n])
        ch_tab[r_new, n] = rhs_v

    max_var_prev = max(
        n + p_par,
        int(np_mod.max(par_basis)) + 1 if p_par > 0 else n,
        int(np_mod.max(par_nonbasis)) + 1 if n > 0 else 0,
    )
    ch_basis = np_mod.empty(p_tot, dtype=np_mod.int64)
    ch_basis[:p_par] = par_basis
    ch_basis[p_par:] = np_mod.arange(max_var_prev, max_var_prev + k_new, dtype=np_mod.int64)
    ch_nonbasis = par_nonbasis.copy()

    y_ch, obj_ch, piv_ch, stalled_ch = _pivot_short_tableau_numpy(
        np_mod,
        ch_tab,
        ch_basis,
        ch_nonbasis,
        c_orig_arr,
        force_bland=(p_tot <= 48),
        budget=max_pivots,
        tol=tol,
    )
    if stalled_ch:
        return None, float("inf"), piv_ch, None, True
    return y_ch, obj_ch, piv_ch, ((ch_tab, ch_basis, ch_nonbasis) if y_ch is not None else None), False


def _dual_simplex_pure_python(
    c_vec: Sequence[float],
    a_ub: Sequence[Sequence[float]],
    b_ub: Sequence[float],
    *,
    max_pivots: int = 2500,
    tol: float = 1e-10,
) -> tuple[list[float] | None, float, int]:
    """Exact Dual-Simplex solver for `min c^T y` s.t. `A_ub y <= b_ub, y >= 0` when `c >= 0`.

    Because `c_j >= 0` for all `j`, the initial slack basis `s = b_ub, y = 0` is 100% dual-feasible
    at iteration 0 (zero Phase-1 artificial variables needed). Uses a C-contiguous NumPy Short (Tucker)
    Tableau + BLAS `np.outer` rank-1 elimination with strict Bland's anti-cycling rule and deterministic
    lexicographic cost-perturbation backup so degenerate LPs (such as Beale 1955) converge in `< 20` pivots.
    """
    n = len(c_vec)
    p = len(b_ub)
    if n == 0:
        return [], 0.0, 0
    if p == 0:
        return [0.0] * n, 0.0, 0

    try:
        import numpy as np  # type: ignore
    except Exception:
        np = None  # type: ignore[assignment]

    if np is not None:
        y_np, obj_np, piv_np, _ = _solve_short_tableau_with_state_numpy(
            np, c_vec, a_ub, b_ub, max_pivots=max_pivots, tol=tol
        )
        return y_np, obj_np, piv_np

    # Pure Python list fallback when NumPy is unavailable (also with exact Bland anti-cycling)
    def _run_py_lists(cost_in: Sequence[float], force_bland: bool, budget: int) -> tuple[list[float] | None, float, int, bool]:
        tot_cols = n + p + 1
        rows: list[list[float]] = []
        for i in range(p):
            r_list = [float(v) for v in a_ub[i]] + [0.0] * p + [float(b_ub[i])]
            r_list[n + i] = 1.0
            rows.append(r_list)
        obj_row = [max(0.0, float(v)) for v in cost_in] + [0.0] * (p + 1)
        basis = list(range(n, n + p))
        use_bland = force_bland or (p <= 48)
        degen_streak = 0
        seen_bases: set[tuple[int, ...]] = set()
        pivots = 0

        while pivots < budget:
            infeas_rows = [i for i in range(p) if rows[i][-1] < -tol]
            if not infeas_rows:
                y_sol = [0.0] * n
                for row_i, b_var in enumerate(basis):
                    if b_var < n:
                        y_sol[b_var] = max(0.0, rows[row_i][-1])
                return y_sol, sum(float(c_vec[j]) * y_sol[j] for j in range(n)), pivots, False

            b_sig = tuple(basis)
            if b_sig in seen_bases:
                if not use_bland:
                    use_bland = True
                    seen_bases.clear()
                else:
                    return None, float("inf"), pivots, True
            seen_bases.add(b_sig)

            if use_bland:
                r = min(infeas_rows, key=lambda i: basis[i])
            else:
                r = min(infeas_rows, key=lambda i: rows[i][-1])

            row_r = rows[r]
            best_k = -1
            best_rat = float("inf")
            for j in range(n + p):
                if row_r[j] < -1e-11:
                    rat = max(0.0, obj_row[j]) / (-row_r[j])
                    if rat < best_rat - 1e-12 or (abs(rat - best_rat) <= 1e-12 and (best_k == -1 or j < best_k)):
                        best_rat = rat
                        best_k = j
            if best_k < 0:
                return None, float("inf"), pivots, False

            if best_rat <= 1e-11:
                degen_streak += 1
                if degen_streak >= 1:
                    use_bland = True
            else:
                degen_streak = 0

            piv = row_r[best_k]
            inv_piv = 1.0 / piv
            for j in range(tot_cols):
                row_r[j] *= inv_piv
            row_r[best_k] = 1.0
            for i in range(p):
                if i == r:
                    continue
                fac = rows[i][best_k]
                if abs(fac) > 1e-15:
                    ri = rows[i]
                    for j in range(tot_cols):
                        ri[j] -= fac * row_r[j]
                    ri[best_k] = 0.0
            fac_o = obj_row[best_k]
            if abs(fac_o) > 1e-15:
                for j in range(tot_cols):
                    obj_row[j] -= fac_o * row_r[j]
                obj_row[best_k] = 0.0
            for j in range(n + p):
                if -1e-9 < obj_row[j] < 0.0:
                    obj_row[j] = 0.0
            basis[r] = best_k
            pivots += 1
        return None, float("inf"), pivots, True

    y_l, obj_l, piv_l, stalled_l = _run_py_lists(c_vec, force_bland=(p <= 48), budget=max_pivots)
    if not stalled_l:
        return y_l, obj_l, piv_l
    c_pert_l = [max(0.0, float(c_vec[j])) + 1.0e-8 * (1.0 + 0.137 * ((j + 1) / float(n + 1))) for j in range(n)]
    y_lp, obj_lp, piv_lp, _ = _run_py_lists(c_pert_l, force_bland=True, budget=max(max_pivots, 600))
    return y_lp, obj_lp, piv_l + piv_lp


def _solve_bound_shifted_lp(
    c_vec: Sequence[float],
    a_ub: Sequence[Sequence[float]],
    b_ub: Sequence[float],
    *,
    prefer_scipy: bool = True,
) -> tuple[list[float] | None, float, str, int]:
    """Solve `min c^T y` s.t. `A_ub y <= b_ub, y >= 0` (`c >= 0`) via `scipy.optimize.linprog` if installed,
    else exact built-in `_dual_simplex_pure_python`.
    """
    if prefer_scipy:
        try:
            from scipy.optimize import linprog  # type: ignore
        except Exception:
            linprog = None
        if linprog is not None:
            res = linprog(
                c=list(c_vec),
                A_ub=list(a_ub) if a_ub else None,
                b_ub=list(b_ub) if b_ub else None,
                bounds=[(0.0, None)] * len(c_vec),
                method="highs",
            )
            if res.success and res.x is not None:
                y_list = [max(0.0, float(v)) for v in res.x]
                return y_list, float(res.fun), "scipy_highs", int(getattr(res, "nit", 0) or 0)
            return None, float("inf"), "scipy_highs", int(getattr(res, "nit", 0) or 0)

    y_sol, obj, pivs = _dual_simplex_pure_python(c_vec, a_ub, b_ub)
    return y_sol, obj, "pure_python_dual_simplex", pivs


def solve_wwtp_gravity_inverts_lp(
    spec: Mapping[str, Any],
    *,
    prefer_scipy: bool = True,
) -> dict[str, Any]:
    """Global Minimum-Excavation Linear Program (LP) & Lazy Branch-and-Bound Pipe Invert Solver (GB 50014 + GB 50289).

    Minimizes `sum_e L_e * (z_ground,e - 0.5 * (z1_e + z2_e))` subject to:
      1. GB 50014 per-DN minimum pipe slopes (`z_u - z_v >= i_min(DN) * L_e`) & vertical riser height preservation
      2. Manhole drop & crown-matching constraints (`z_out <= z_in - max(drop_min, D_out - D_in)`)
      3. Minimum & maximum soil cover depth constraints (`cover_min <= z_ground - (z_invert + D_crown) <= cover_max`)
      4. GB 50289 potable-over-sewer & 3D crossing/collinear vertical clearance (`z_upper_bot - z_lower_top >= clearance_min`)
         with single-boolean collinear ordering (zero X-scissor clashes) and lazy conflict Branch-and-Bound.
    """
    if not isinstance(spec, Mapping):
        raise ValueError(f"spec must be a mapping, got {type(spec).__name__}")
    cfg = dict(spec)
    ground_m, _, elevation_datum, _, _ = _resolve_wwtp_datum_and_defaults(cfg)
    tanks_raw = list(cfg.get("tanks") if "tanks" in cfg and cfg["tanks"] is not None else ())
    parsed_tanks = [tp for ti, tk in enumerate(tanks_raw) if (tp := _parse_tank_spec(tk, ti)) is not None]
    if "pipes" in cfg and cfg["pipes"] is not None:
        raw_pipes = [dict(p) for p in cfg["pipes"]]
    else:
        raw_pipes = [
            {
                **p,
                "z1_invert_m": round(float(p["z1_invert_m"]) + ground_m, 4),
                "z2_invert_m": round(float(p["z2_invert_m"]) + ground_m, 4),
            }
            for p in DEFAULT_YARD_PIPES
        ]
    if not raw_pipes:
        raise ValueError("pipes must contain at least one pipe segment")

    # Pre-solve topological connectivity snapshot (`<= 10 mm` planar endpoint contact or shared manhole/tee)
    orig_shared_joints: list[dict[str, Any]] = _extract_shared_pipe_joints(raw_pipes)
    expected_joints = cfg.get("expected_joints") or cfg.get("expected_connections")
    original_pipes = cfg.get("original_pipes") or cfg.get("pre_solve_pipes") or cfg.get("reference_pipes")
    if isinstance(expected_joints, Sequence) and not isinstance(expected_joints, (str, bytes)):
        orig_shared_joints.extend(dict(j) for j in expected_joints)
    if isinstance(original_pipes, Sequence) and not isinstance(original_pipes, (str, bytes)):
        orig_shared_joints.extend(_extract_shared_pipe_joints(original_pipes))

    # Embed `connected_joints` metadata on raw_pipes so downstream standalone `audit_wwtp_yard_piping_3d(opt_pipes)`
    # also enforces topological joint conservation without requiring external arguments.
    id_by_raw_idx = [
        str(rp.get("id") or rp.get("pipe_id") or f"P-{idx_r + 1:02d}")
        for idx_r, rp in enumerate(raw_pipes)
    ]
    raw_idx_by_id = {pid_r: idx_r for idx_r, pid_r in enumerate(id_by_raw_idx)}
    orig_joint_by_idx: dict[int, list[tuple[int, int, int, str, float]]] = {}
    for j_item in orig_shared_joints:
        pa_j = str(j_item["pipe_a"])
        ea_j = int(j_item["ep_a"])
        pb_j = str(j_item["pipe_b"])
        eb_j = int(j_item["ep_b"])
        jk_j = str(j_item.get("joint_kind", "pressure"))
        og_j = float(j_item.get("orig_xy_gap_m", 0.0))
        ia_j = raw_idx_by_id.get(pa_j)
        ib_j = raw_idx_by_id.get(pb_j)
        if ia_j is not None and ib_j is not None and ia_j != ib_j:
            orig_joint_by_idx.setdefault(ia_j, []).append((ea_j, ib_j, eb_j, jk_j, og_j))
            orig_joint_by_idx.setdefault(ib_j, []).append((eb_j, ia_j, ea_j, jk_j, og_j))
        if ia_j is not None:
            cjs_a = list(raw_pipes[ia_j].get("connected_joints") or ())
            cjs_a.append({"self_ep": ea_j, "peer_id": pb_j, "peer_ep": eb_j, "joint_kind": jk_j, "orig_xy_gap_m": og_j})
            raw_pipes[ia_j]["connected_joints"] = cjs_a
        if ib_j is not None:
            cjs_b = list(raw_pipes[ib_j].get("connected_joints") or ())
            cjs_b.append({"self_ep": eb_j, "peer_id": pa_j, "peer_ep": ea_j, "joint_kind": jk_j, "orig_xy_gap_m": og_j})
            raw_pipes[ib_j]["connected_joints"] = cjs_b

    cover_min = float(cfg.get("min_cover_depth_m", 0.70))
    cover_max = float(cfg.get("max_cover_depth_m", 9.50))
    if cover_max <= cover_min + 0.20:
        raise ValueError(f"max_cover_depth_m ({cover_max}) must exceed min_cover_depth_m ({cover_min}) by >= 0.20 m")
    min_v_clear = float(cfg.get("min_vertical_clearance_m", 0.15))
    min_h_clear = float(cfg.get("min_horizontal_clearance_m", 0.50))
    min_slope_floor = float(cfg.get("min_gravity_slope_permille", 1.0))
    drop_min = float(cfg.get("min_manhole_drop_m", 0.02))
    use_dn_slopes = bool(cfg.get("use_gb50014_dn_slopes", True))

    def _build_pipe_records(pipe_dicts: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        recs: list[dict[str, Any]] = []
        for idx, p in enumerate(pipe_dicts):
            pid = str(p.get("id") or p.get("pipe_id") or f"P-{idx + 1:02d}")
            dn_mm = max(50.0, float(p.get("dn_mm", 500.0)))
            dn_m = dn_mm / 1000.0
            wall_t = max(0.012, 0.08 * dn_m)
            od_m = dn_m + 2.0 * wall_t
            x1, y1 = float(p["x1_m"]), float(p["y1_m"])
            x2, y2 = float(p["x2_m"]), float(p["y2_m"])
            z1_init = float(p.get("z1_invert_m", ground_m - cover_min - dn_m - 0.2))
            z2_init = float(p.get("z2_invert_m", z1_init - 0.05))
            hlen = math.hypot(x2 - x1, y2 - y1)
            sys_str = str(p.get("system") or p.get("medium") or "工艺管道")
            sys_grp = _classify_pipe_system(sys_str)
            is_press = _infer_pipe_pressure_mode(p)
            gz1 = float(p.get("ground_z1_m", ground_m))
            gz2 = float(p.get("ground_z2_m", ground_m))

            dn_i_permille = _gb50014_min_slope_permille(dn_mm, system_group=sys_grp) if use_dn_slopes else min_slope_floor
            exp_i_permille = float(p.get("min_slope_permille", 0.0) or 0.0)
            req_permille = 0.0 if is_press else max(min_slope_floor, dn_i_permille, exp_i_permille)
            recs.append(
                {
                    "orig": dict(p),
                    "idx": idx,
                    "id": pid,
                    "system": sys_str,
                    "system_group": sys_grp,
                    "pressure_pipe": is_press,
                    "steel_casing": bool(_parse_optional_bool(p.get("steel_casing"), field_name="steel_casing")),
                    "dn_mm": dn_mm,
                    "dn_m": dn_m,
                    "wall_t_m": wall_t,
                    "outer_d_m": od_m,
                    "d_crown_m": dn_m + wall_t,
                    "x1_m": x1,
                    "y1_m": y1,
                    "x2_m": x2,
                    "y2_m": y2,
                    "z1_init": z1_init,
                    "z2_init": z2_init,
                    "gz1_m": gz1,
                    "gz2_m": gz2,
                    "length_m": hlen,
                    "is_vertical": hlen <= 1e-6,
                    "req_slope_permille": req_permille,
                    "req_slope_ratio": (req_permille / 1000.0) + (2.0e-5 if not is_press else 0.0),
                    "start_mh": None,
                    "end_mh": None,
                }
            )
        return recs

    def _solve_bnb_for_records(
        p_records: list[dict[str, Any]],
        *,
        extra_z_rows: Sequence[tuple[dict[int, float], float, str]] = (),
    ) -> dict[str, Any]:
        m = len(p_records)
        n_vars = 2 * m
        u_bounds = [0.0] * n_vars
        l_bounds = [0.0] * n_vars
        c_y = [0.0] * n_vars

        # Identify which vertical risers actually connect to horizontal pipes
        vert_has_horiz_conn = [False] * m
        for e, pr in enumerate(p_records):
            if not pr["is_vertical"]:
                continue
            ep_tol_v = 0.02 if pr["pressure_pipe"] else 0.25
            for f_i, pf in enumerate(p_records):
                if f_i == e or pf["is_vertical"]:
                    continue
                if pf["pressure_pipe"] == pr["pressure_pipe"] and pf["system_group"] == pr["system_group"]:
                    if (
                        math.hypot(pf["x1_m"] - pr["x1_m"], pf["y1_m"] - pr["y1_m"]) <= ep_tol_v
                        or math.hypot(pf["x2_m"] - pr["x1_m"], pf["y2_m"] - pr["y1_m"]) <= ep_tol_v
                    ):
                        vert_has_horiz_conn[e] = True
                        break

        for e, pr in enumerate(p_records):
            raw_p = pr["orig"]
            if pr["is_vertical"]:
                u1 = max(pr["gz1_m"] - pr["d_crown_m"] - cover_min - 1.0e-3, pr["z1_init"] + 2.0)
                u2 = max(pr["gz2_m"] - pr["d_crown_m"] - cover_min - 1.0e-3, pr["z2_init"] + 2.0)
                l1 = min(pr["gz1_m"] - pr["d_crown_m"] - cover_max, pr["z1_init"] - 2.0)
                l2 = min(pr["gz2_m"] - pr["d_crown_m"] - cover_max, pr["z2_init"] - 2.0)
                if pr["pressure_pipe"] and not vert_has_horiz_conn[e]:
                    dz_v = pr["z1_init"] - pr["z2_init"]
                    if abs(dz_v) < 0.10:
                        dz_v = 0.50 if dz_v >= 0.0 else -0.50
                    if raw_p.get("fixed_z1_m") is None and raw_p.get("fixed_z2_m") is None:
                        u1 = l1 = pr["z1_init"]
                        u2 = l2 = pr["z1_init"] - dz_v
                elif not pr["pressure_pipe"] and not vert_has_horiz_conn[e] and raw_p.get("fixed_z1_m") is None:
                    u1 = min(u1, max(pr["z1_init"], pr["gz1_m"] - pr["d_crown_m"] - cover_min - 1.0e-3))
            else:
                u1 = pr["gz1_m"] - pr["d_crown_m"] - cover_min - 1.0e-3
                u2 = pr["gz2_m"] - pr["d_crown_m"] - cover_min - 1.0e-3
                l1 = pr["gz1_m"] - pr["d_crown_m"] - cover_max
                l2 = pr["gz2_m"] - pr["d_crown_m"] - cover_max

            if raw_p.get("max_z1_m") is not None:
                u1 = min(u1, float(raw_p["max_z1_m"]))
            if raw_p.get("max_z2_m") is not None:
                u2 = min(u2, float(raw_p["max_z2_m"]))
            if raw_p.get("min_z1_m") is not None:
                l1 = max(l1, float(raw_p["min_z1_m"]))
            if raw_p.get("min_z2_m") is not None:
                l2 = max(l2, float(raw_p["min_z2_m"]))
            if raw_p.get("fixed_z1_m") is not None:
                fz1 = float(raw_p["fixed_z1_m"])
                u1 = min(u1, fz1)
                l1 = fz1
            if raw_p.get("fixed_z2_m") is not None:
                fz2 = float(raw_p["fixed_z2_m"])
                u2 = min(u2, fz2)
                l2 = fz2

            u_bounds[2 * e] = u1
            u_bounds[2 * e + 1] = u2
            l_bounds[2 * e] = l1
            l_bounds[2 * e + 1] = l2
            if pr["is_vertical"]:
                c_y[2 * e] = 1.0e-3
                c_y[2 * e + 1] = 1.0e-3
            else:
                w_len = max(0.50, pr["length_m"])
                c_y[2 * e] = 0.5 * w_len
                c_y[2 * e + 1] = 0.5 * w_len

        for j in range(n_vars):
            if u_bounds[j] < l_bounds[j] - 1e-9:
                return {
                    "feasible": False,
                    "best_z": None,
                    "solver_backend": "scipy_highs" if prefer_scipy else "pure_python_dual_simplex",
                    "pivot_count": 0,
                    "constraint_counts": {},
                }

        base_z_rows: list[tuple[dict[int, float], float, str]] = list(extra_z_rows)

        # 1) Slope & vertical-riser span constraints per pipe
        slope_constraint_cnt = 0
        for e, pr in enumerate(p_records):
            i1, i2 = 2 * e, 2 * e + 1
            if pr["is_vertical"]:
                if pr["pressure_pipe"]:
                    dz_lock = pr["z1_init"] - pr["z2_init"]
                    if abs(dz_lock) < 0.10:
                        dz_lock = 0.50 if dz_lock >= 0.0 else -0.50
                    # Lock exact signed riser elevation difference `z1 - z2 == dz_lock` (never flatten to 0!)
                    base_z_rows.append(({i1: 1.0, i2: -1.0}, dz_lock, "pressure_riser_span"))
                    base_z_rows.append(({i1: -1.0, i2: 1.0}, -dz_lock, "pressure_riser_span"))
                    slope_constraint_cnt += 1
                else:
                    min_riser_drop = max(0.50, abs(pr["z1_init"] - pr["z2_init"]))
                    base_z_rows.append(({i1: -1.0, i2: 1.0}, -min_riser_drop, "riser_drop"))
                    slope_constraint_cnt += 1
            elif not pr["pressure_pipe"]:
                req_dz = pr["req_slope_ratio"] * pr["length_m"] + 2.0e-4
                base_z_rows.append(({i1: -1.0, i2: 1.0}, -req_dz, "gb50014_slope"))
                slope_constraint_cnt += 1
            else:
                min_forced_dz = max(0.0, l_bounds[i1] - u_bounds[i2], l_bounds[i2] - u_bounds[i1])
                max_p_dz = max(0.25, 0.04 * pr["length_m"], min_forced_dz + 1.0e-4)
                base_z_rows.append(({i1: 1.0, i2: -1.0}, max_p_dz, "pressure_grade"))
                base_z_rows.append(({i1: -1.0, i2: 1.0}, max_p_dz, "pressure_grade"))

        # 2) Manhole drop & crown-matching (`管顶平接`) + pressure elbow continuity
        manhole_constraint_cnt = 0
        for a in range(m):
            pa = p_records[a]
            for b in range(m):
                if a == b:
                    continue
                pb = p_records[b]
                if pa["pressure_pipe"] != pb["pressure_pipe"] or pa["system_group"] != pb["system_group"]:
                    continue
                ep_tol = 0.02 if pa["pressure_pipe"] else 0.25
                if pa["is_vertical"] and pb["is_vertical"]:
                    continue
                if pa["is_vertical"] or pb["is_vertical"]:
                    if pa["pressure_pipe"] and not pa["is_vertical"] and pb["is_vertical"]:
                        # Horizontal pa meeting vertical riser pb at either horizontal end
                        for _ep_ha, x_ha, y_ha, z_ha, v_ha in (
                            (1, pa["x1_m"], pa["y1_m"], pa["z1_init"], 2 * a),
                            (2, pa["x2_m"], pa["y2_m"], pa["z2_init"], 2 * a + 1),
                        ):
                            if math.hypot(x_ha - pb["x1_m"], y_ha - pb["y1_m"]) <= ep_tol:
                                if abs(z_ha - pb["z1_init"]) <= 0.60:
                                    base_z_rows.append(({2 * b: 1.0, v_ha: -1.0}, 0.0, "pressure_riser_elbow"))
                                    base_z_rows.append(({v_ha: 1.0, 2 * b: -1.0}, 0.0, "pressure_riser_elbow"))
                                elif abs(z_ha - pb["z2_init"]) <= 0.60:
                                    base_z_rows.append(({2 * b + 1: 1.0, v_ha: -1.0}, 0.0, "pressure_riser_elbow"))
                                    base_z_rows.append(({v_ha: 1.0, 2 * b + 1: -1.0}, 0.0, "pressure_riser_elbow"))
                    continue

                if pa["pressure_pipe"]:
                    if a < b:
                        ov_pe = _segment_collinear_overlap_2d(
                            pa["x1_m"], pa["y1_m"], pa["x2_m"], pa["y2_m"],
                            pb["x1_m"], pb["y1_m"], pb["x2_m"], pb["y2_m"],
                        )
                        if ov_pe is not None and ov_pe["overlap_length_m"] > 0.25:
                            continue
                        pts_pa = ((2 * a, pa["x1_m"], pa["y1_m"], pa["z1_init"]), (2 * a + 1, pa["x2_m"], pa["y2_m"], pa["z2_init"]))
                        pts_pb = ((2 * b, pb["x1_m"], pb["y1_m"], pb["z1_init"]), (2 * b + 1, pb["x2_m"], pb["y2_m"], pb["z2_init"]))
                        best_ep_pair: tuple[float, int, int] | None = None
                        for va_i, xa_i, ya_i, za_i in pts_pa:
                            for vb_i, xb_i, yb_i, zb_i in pts_pb:
                                d_ep = math.hypot(xa_i - xb_i, ya_i - yb_i)
                                if d_ep <= ep_tol and abs(za_i - zb_i) <= 0.60:
                                    if best_ep_pair is None or d_ep < best_ep_pair[0]:
                                        best_ep_pair = (d_ep, va_i, vb_i)
                        if best_ep_pair is not None:
                            _, va_sel, vb_sel = best_ep_pair
                            base_z_rows.append(({vb_sel: 1.0, va_sel: -1.0}, 0.0, "pressure_elbow"))
                            base_z_rows.append(({va_sel: 1.0, vb_sel: -1.0}, 0.0, "pressure_elbow"))
                elif math.hypot(pa["x2_m"] - pb["x1_m"], pa["y2_m"] - pb["y1_m"]) <= ep_tol:
                    crown_drop = max(0.0, pb["dn_m"] - pa["dn_m"])
                    eff_drop = max(drop_min, crown_drop) + 2.0e-4
                    base_z_rows.append(({2 * b: 1.0, 2 * a + 1: -1.0}, -eff_drop, "manhole_drop_crown"))
                    manhole_constraint_cnt += 1

        # 3) Max cover lower bounds (`z_j >= l_j`) & fixed bounds (`z_j == u_j`)
        cover_constraint_cnt = 0
        for j in range(n_vars):
            base_z_rows.append(({j: -1.0}, -l_bounds[j], "max_cover"))
            cover_constraint_cnt += 2
            if abs(u_bounds[j] - l_bounds[j]) <= 1e-9:
                base_z_rows.append(({j: 1.0}, u_bounds[j], "fixed_invert"))

        def _req_sep_pair(u_idx: int, l_idx: int) -> float:
            pu = p_records[u_idx]
            pl = p_records[l_idx]
            return pl["dn_m"] + pl["wall_t_m"] + pu["wall_t_m"] + min_v_clear + 0.015

        def _corridor_capsule_span_1d(
            ax1: float,
            ay1: float,
            ax2: float,
            ay2: float,
            bx1: float,
            by1: float,
            bx2: float,
            by2: float,
            radius: float,
        ) -> tuple[float, float] | None:
            """Return parameter span `(sa_0, sa_1)` where segment `A(s)` lies within 2D distance `radius` of segment `B`."""
            lb = math.hypot(bx2 - bx1, by2 - by1)
            spans: list[tuple[float, float]] = []
            if lb > 1e-9:
                ux_b, uy_b = (bx2 - bx1) / lb, (by2 - by1) / lb
                nx_b, ny_b = -uy_b, ux_b
                dax, day = ax2 - ax1, ay2 - ay1
                fx, fy = ax1 - bx1, ay1 - by1
                dp0 = fx * nx_b + fy * ny_b
                dp1 = dp0 + dax * nx_b + day * ny_b
                ql0 = fx * ux_b + fy * uy_b
                ql1 = ql0 + dax * ux_b + day * uy_b
                sp_strip = _clip_linear_band_1d(dp0, dp1, lo=-radius, hi=radius, t_bounds=(0.0, 1.0))
                if sp_strip is not None:
                    sp_strip = _clip_linear_band_1d(ql0, ql1, lo=0.0, hi=lb, t_bounds=sp_strip)
                if sp_strip is not None:
                    spans.append(sp_strip)
            c0 = _segment_circle_clip_2d(ax1, ay1, ax2, ay2, bx1, by1, radius)
            if c0 is not None:
                spans.append(c0)
            c1 = _segment_circle_clip_2d(ax1, ay1, ax2, ay2, bx2, by2, radius)
            if c1 is not None:
                spans.append(c1)
            if not spans:
                return None
            return min(s[0] for s in spans), max(s[1] for s in spans)

        def _proj_param_on_seg(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
            dx, dy = x2 - x1, y2 - y1
            l2 = dx * dx + dy * dy
            if l2 <= 1e-12:
                return 0.0
            return max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))

        # 4) Crossing, shallow-angle corridor, collinear, & vertical-riser 3D clearance constraints (GB 50289 + 3D outer wall)
        #    Inequality tuple `(u_idx, l_idx, t_u, t_l, req_sep)` enforces `z_inv(u_idx, t_u) - z_inv(l_idx, t_l) >= req_sep`.
        Ineq5 = tuple[int, int, float, float, float]
        fixed_crossings: list[Ineq5] = []
        fixed_pair_count = 0
        # `(pref_u_idx, pref_l_idx, branch0_ineqs, branch1_ineqs, rep_tu, rep_tl)`
        ambig_disjunctions: list[tuple[int, int, list[Ineq5], list[Ineq5], float, float]] = []

        for a in range(m):
            pa = p_records[a]
            for b in range(a + 1, m):
                pb = p_records[b]
                od_half = 0.5 * (pa["outer_d_m"] + pb["outer_d_m"])
                ta_tier = _sanitary_quality_tier(pa["system_group"])
                tb_tier = _sanitary_quality_tier(pb["system_group"])
                has_sanitary_order = (
                    ta_tier is not None
                    and tb_tier is not None
                    and ta_tier != tb_tier
                    and not (pa["steel_casing"] or pb["steel_casing"])
                )

                # Case 4a: Vertical riser(s) vs vertical or horizontal/sloped pipe
                if pa["is_vertical"] or pb["is_vertical"]:
                    if pa["is_vertical"] and pb["is_vertical"]:
                        dh_vv = math.hypot(pa["x1_m"] - pb["x1_m"], pa["y1_m"] - pb["y1_m"])
                        if dh_vv - od_half >= min_h_clear - 1e-6:
                            continue
                        tva_top, tva_bot = (
                            (0.0, 1.0) if (not pa["pressure_pipe"] or pa["z1_init"] >= pa["z2_init"]) else (1.0, 0.0)
                        )
                        tvb_top, tvb_bot = (
                            (0.0, 1.0) if (not pb["pressure_pipe"] or pb["z1_init"] >= pb["z2_init"]) else (1.0, 0.0)
                        )
                        br_a_over_b: list[Ineq5] = [(a, b, tva_bot, tvb_top, min_v_clear + 0.015)]
                        br_b_over_a: list[Ineq5] = [(b, a, tvb_bot, tva_top, min_v_clear + 0.015)]
                        if has_sanitary_order:
                            assert ta_tier is not None and tb_tier is not None
                            fixed_pair_count += 1
                            fixed_crossings.extend(br_a_over_b if ta_tier > tb_tier else br_b_over_a)
                        else:
                            ambig_disjunctions.append((a, b, br_a_over_b, br_b_over_a, tva_bot, tvb_top))
                        continue

                    v_idx, h_idx = (a, b) if pa["is_vertical"] else (b, a)
                    pv, ph = p_records[v_idx], p_records[h_idx]
                    xv, yv = pv["x1_m"], pv["y1_m"]
                    lh = ph["length_m"]
                    dxh, dyh = ph["x2_m"] - ph["x1_m"], ph["y2_m"] - ph["y1_m"]
                    t_proj_raw = ((xv - ph["x1_m"]) * dxh + (yv - ph["y1_m"]) * dyh) / max(lh * lh, 1e-12)
                    th0, th1 = 0.0, 1.0
                    if ph["pressure_pipe"] == pv["pressure_pipe"] and ph["system_group"] == pv["system_group"]:
                        ep_tol_v = 0.15 if ph["pressure_pipe"] else 0.25
                        trim_v = min(1.2, 0.28 * lh, max(0.85, od_half + min_h_clear + 0.05))
                        if math.hypot(ph["x1_m"] - xv, ph["y1_m"] - yv) <= ep_tol_v and t_proj_raw <= 1e-4:
                            th0 = max(th0, trim_v / lh)
                        if math.hypot(ph["x2_m"] - xv, ph["y2_m"] - yv) <= ep_tol_v and t_proj_raw >= 1.0 - 1e-4:
                            th1 = min(th1, 1.0 - trim_v / lh)
                    if th1 <= th0 + 1e-5:
                        continue

                    r_horiz = od_half + min_h_clear
                    clip_vh = _segment_circle_clip_2d(
                        ph["x1_m"], ph["y1_m"], ph["x2_m"], ph["y2_m"], xv, yv, r_horiz
                    )
                    if clip_vh is None:
                        continue
                    ta_vh = max(th0, clip_vh[0])
                    tb_vh = min(th1, clip_vh[1])
                    if tb_vh < ta_vh - 1e-9:
                        continue
                    tb_vh = max(ta_vh, tb_vh)
                    t_pts_h = [ta_vh] if abs(tb_vh - ta_vh) <= 1e-4 else [ta_vh, tb_vh]

                    tv_top, tv_bot = (
                        (0.0, 1.0) if (not pv["pressure_pipe"] or pv["z1_init"] >= pv["z2_init"]) else (1.0, 0.0)
                    )
                    lv_top = (1.0 - tv_top) * l_bounds[2 * v_idx] + tv_top * l_bounds[2 * v_idx + 1]
                    req_above_full = pv["outer_d_m"] + ph["wall_t_m"] + min_v_clear + 0.015
                    req_above_cyl = ph["wall_t_m"] + min_v_clear + 0.015
                    can_fit_full_above = all(
                        ((1.0 - th_p) * u_bounds[2 * h_idx] + th_p * u_bounds[2 * h_idx + 1]) - lv_top
                        >= req_above_full - 1e-6
                        for th_p in t_pts_h
                    )
                    eff_req_above = req_above_full if can_fit_full_above else req_above_cyl
                    req_below = ph["outer_d_m"] + min_v_clear + 0.015

                    br_h_above_v: list[Ineq5] = [(h_idx, v_idx, th_p, tv_top, eff_req_above) for th_p in t_pts_h]
                    br_v_above_h: list[Ineq5] = [(v_idx, h_idx, tv_bot, th_p, req_below) for th_p in t_pts_h]

                    th_tier = _sanitary_quality_tier(ph["system_group"])
                    tv_tier = _sanitary_quality_tier(pv["system_group"])
                    if (
                        th_tier is not None
                        and tv_tier is not None
                        and th_tier != tv_tier
                        and not (ph["steel_casing"] or pv["steel_casing"])
                    ):
                        fixed_pair_count += 1
                        fixed_crossings.extend(br_h_above_v if th_tier > tv_tier else br_v_above_h)
                    else:
                        t_mid_vh = 0.5 * (ta_vh + tb_vh)
                        ambig_disjunctions.append((h_idx, v_idx, br_h_above_v, br_v_above_h, t_mid_vh, tv_top))
                    continue

                # Case 4b: Non-vertical pair `(pa, pb)`
                ep_shared_tol = 0.02 if pa["pressure_pipe"] else 0.25
                if (
                    pa["pressure_pipe"] == pb["pressure_pipe"]
                    and pa["system_group"] == pb["system_group"]
                    and min(
                        math.hypot(pa["x1_m"] - pb["x1_m"], pa["y1_m"] - pb["y1_m"]),
                        math.hypot(pa["x1_m"] - pb["x2_m"], pa["y1_m"] - pb["y2_m"]),
                        math.hypot(pa["x2_m"] - pb["x1_m"], pa["y2_m"] - pb["y1_m"]),
                        math.hypot(pa["x2_m"] - pb["x2_m"], pa["y2_m"] - pb["y2_m"]),
                    ) <= ep_shared_tol
                ):
                    raw_x = _segment_intersection_2d(
                        pa["x1_m"], pa["y1_m"], pa["x2_m"], pa["y2_m"],
                        pb["x1_m"], pb["y1_m"], pb["x2_m"], pb["y2_m"],
                    )
                    if raw_x is None or min(raw_x[2], 1.0 - raw_x[2], raw_x[3], 1.0 - raw_x[3]) <= 0.03:
                        continue

                br_a_over_b_hh: list[Ineq5] = []
                br_b_over_a_hh: list[Ineq5] = []
                rep_ta, rep_tb = 0.5, 0.5

                def _append_corridor_envelope_ineqs(
                    seed_sa: float,
                    seed_tb: float,
                ) -> None:
                    r_corr_h = od_half + min_h_clear
                    r_corr_3d = od_half + min_v_clear + 0.02
                    corr_samples: list[tuple[float, float]] = []
                    sp_a_h = _corridor_capsule_span_1d(
                        pa["x1_m"], pa["y1_m"], pa["x2_m"], pa["y2_m"],
                        pb["x1_m"], pb["y1_m"], pb["x2_m"], pb["y2_m"],
                        r_corr_h,
                    )
                    if sp_a_h is not None:
                        for sa_c in sp_a_h:
                            xa_c = pa["x1_m"] + sa_c * (pa["x2_m"] - pa["x1_m"])
                            ya_c = pa["y1_m"] + sa_c * (pa["y2_m"] - pa["y1_m"])
                            tb_c = _proj_param_on_seg(xa_c, ya_c, pb["x1_m"], pb["y1_m"], pb["x2_m"], pb["y2_m"])
                            corr_samples.append((sa_c, tb_c))
                    sp_b_h = _corridor_capsule_span_1d(
                        pb["x1_m"], pb["y1_m"], pb["x2_m"], pb["y2_m"],
                        pa["x1_m"], pa["y1_m"], pa["x2_m"], pa["y2_m"],
                        r_corr_h,
                    )
                    if sp_b_h is not None:
                        for tb_c in sp_b_h:
                            xb_c = pb["x1_m"] + tb_c * (pb["x2_m"] - pb["x1_m"])
                            yb_c = pb["y1_m"] + tb_c * (pb["y2_m"] - pb["y1_m"])
                            sa_c = _proj_param_on_seg(xb_c, yb_c, pa["x1_m"], pa["y1_m"], pa["x2_m"], pa["y2_m"])
                            corr_samples.append((sa_c, tb_c))
                    sp_a_3d = _corridor_capsule_span_1d(
                        pa["x1_m"], pa["y1_m"], pa["x2_m"], pa["y2_m"],
                        pb["x1_m"], pb["y1_m"], pb["x2_m"], pb["y2_m"],
                        r_corr_3d,
                    )
                    if sp_a_3d is not None and (sp_a_3d[1] - sp_a_3d[0]) * pa["length_m"] > 0.25:
                        for frac_3d in (0.0, 0.20, 0.35, 0.50, 0.65, 0.80, 1.0):
                            sa_c = sp_a_3d[0] + frac_3d * (sp_a_3d[1] - sp_a_3d[0])
                            xa_c = pa["x1_m"] + sa_c * (pa["x2_m"] - pa["x1_m"])
                            ya_c = pa["y1_m"] + sa_c * (pa["y2_m"] - pa["y1_m"])
                            tb_c = _proj_param_on_seg(xa_c, ya_c, pb["x1_m"], pb["y1_m"], pb["x2_m"], pb["y2_m"])
                            corr_samples.append((sa_c, tb_c))
                    sp_b_3d = _corridor_capsule_span_1d(
                        pb["x1_m"], pb["y1_m"], pb["x2_m"], pb["y2_m"],
                        pa["x1_m"], pa["y1_m"], pa["x2_m"], pa["y2_m"],
                        r_corr_3d,
                    )
                    if sp_b_3d is not None and (sp_b_3d[1] - sp_b_3d[0]) * pb["length_m"] > 0.25:
                        for frac_3d in (0.0, 0.20, 0.35, 0.50, 0.65, 0.80, 1.0):
                            tb_c = sp_b_3d[0] + frac_3d * (sp_b_3d[1] - sp_b_3d[0])
                            xb_c = pb["x1_m"] + tb_c * (pb["x2_m"] - pb["x1_m"])
                            yb_c = pb["y1_m"] + tb_c * (pb["y2_m"] - pb["y1_m"])
                            sa_c = _proj_param_on_seg(xb_c, yb_c, pa["x1_m"], pa["y1_m"], pa["x2_m"], pa["y2_m"])
                            corr_samples.append((sa_c, tb_c))

                    dedup_corr: list[tuple[float, float]] = [(seed_sa, seed_tb)]
                    for sa_c, tb_c in corr_samples:
                        if any(abs(sa_c - p0) <= 1.5e-3 and abs(tb_c - p1) <= 1.5e-3 for p0, p1 in dedup_corr):
                            continue
                        dedup_corr.append((sa_c, tb_c))
                        xa_c = pa["x1_m"] + sa_c * (pa["x2_m"] - pa["x1_m"])
                        ya_c = pa["y1_m"] + sa_c * (pa["y2_m"] - pa["y1_m"])
                        xb_c = pb["x1_m"] + tb_c * (pb["x2_m"] - pb["x1_m"])
                        yb_c = pb["y1_m"] + tb_c * (pb["y2_m"] - pb["y1_m"])
                        d_xy = math.hypot(xa_c - xb_c, ya_c - yb_c)
                        if d_xy < r_corr_3d:
                            req_dz_c = min(r_corr_3d, 1.022 * math.sqrt(max(0.0, r_corr_3d * r_corr_3d - d_xy * d_xy)))
                        else:
                            req_dz_c = 0.02
                        req_ab_c = max(0.015, req_dz_c + 0.5 * (pb["dn_m"] - pa["dn_m"]))
                        req_ba_c = max(0.015, req_dz_c + 0.5 * (pa["dn_m"] - pb["dn_m"]))
                        br_a_over_b_hh.append((a, b, sa_c, tb_c, req_ab_c))
                        br_b_over_a_hh.append((b, a, tb_c, sa_c, req_ba_c))

                hit = _segment_intersection_2d(
                    pa["x1_m"], pa["y1_m"], pa["x2_m"], pa["y2_m"],
                    pb["x1_m"], pb["y1_m"], pb["x2_m"], pb["y2_m"],
                )
                if hit is not None:
                    sa_hit, tb_hit = hit[2], hit[3]
                    rep_ta, rep_tb = sa_hit, tb_hit
                    br_a_over_b_hh.append((a, b, sa_hit, tb_hit, _req_sep_pair(a, b)))
                    br_b_over_a_hh.append((b, a, tb_hit, sa_hit, _req_sep_pair(b, a)))
                    la_hh, lb_hh = pa["length_m"], pb["length_m"]
                    sin_hh = (
                        abs(
                            (pa["x2_m"] - pa["x1_m"]) * (pb["y2_m"] - pb["y1_m"])
                            - (pa["y2_m"] - pa["y1_m"]) * (pb["x2_m"] - pb["x1_m"])
                        )
                        / (la_hh * lb_hh)
                        if (la_hh > 1e-6 and lb_hh > 1e-6)
                        else 1.0
                    )
                    if sin_hh <= 0.45:
                        _append_corridor_envelope_ineqs(sa_hit, tb_hit)
                else:
                    ov = _segment_collinear_overlap_2d(
                        pa["x1_m"], pa["y1_m"], pa["x2_m"], pa["y2_m"],
                        pb["x1_m"], pb["y1_m"], pb["x2_m"], pb["y2_m"],
                    )
                    if ov is not None and (ov["perp_dist_m"] - od_half) < min_h_clear - 1e-6:
                        rep_ta = 0.5 * (ov["ta_start"] + ov["ta_end"])
                        rep_tb = 0.5 * (ov["tb_start"] + ov["tb_end"])
                        for ta_p, tb_p in ((ov["ta_start"], ov["tb_start"]), (ov["ta_end"], ov["tb_end"])):
                            br_a_over_b_hh.append((a, b, ta_p, tb_p, _req_sep_pair(a, b)))
                            br_b_over_a_hh.append((b, a, tb_p, ta_p, _req_sep_pair(b, a)))
                    else:
                        s2, t2, d2d = _closest_points_segments_nd(
                            (pa["x1_m"], pa["y1_m"]),
                            (pa["x2_m"], pa["y2_m"]),
                            (pb["x1_m"], pb["y1_m"]),
                            (pb["x2_m"], pb["y2_m"]),
                        )
                        if d2d - od_half < min_h_clear - 1e-6:
                            rep_ta, rep_tb = s2, t2
                            br_a_over_b_hh.append((a, b, s2, t2, _req_sep_pair(a, b)))
                            br_b_over_a_hh.append((b, a, t2, s2, _req_sep_pair(b, a)))
                            _append_corridor_envelope_ineqs(s2, t2)

                if not br_a_over_b_hh:
                    continue

                if has_sanitary_order:
                    assert ta_tier is not None and tb_tier is not None
                    fixed_pair_count += 1
                    fixed_crossings.extend(br_a_over_b_hh if ta_tier > tb_tier else br_b_over_a_hh)
                else:
                    pref_a_over_b = (
                        (not pa["pressure_pipe"] and pb["pressure_pipe"])
                        or (pa["pressure_pipe"] == pb["pressure_pipe"] and pa["dn_mm"] >= pb["dn_mm"])
                    )
                    if pref_a_over_b:
                        ambig_disjunctions.append((a, b, br_a_over_b_hh, br_b_over_a_hh, rep_ta, rep_tb))
                    else:
                        ambig_disjunctions.append((b, a, br_b_over_a_hh, br_a_over_b_hh, rep_tb, rep_ta))

        def _ineq_row(u_idx: int, l_idx: int, t_u: float, t_l: float, req_sep: float) -> tuple[dict[int, float], float]:
            coefs: dict[int, float] = {}
            for var_i, w_val in (
                (2 * l_idx, 1.0 - t_l),
                (2 * l_idx + 1, t_l),
                (2 * u_idx, -(1.0 - t_u)),
                (2 * u_idx + 1, -t_u),
            ):
                if abs(w_val) > 1e-9:
                    coefs[var_i] = coefs.get(var_i, 0.0) + w_val
            return coefs, -req_sep

        # Decompose into connected pipe components so decoupled sub-networks solve independently in O(sum_c)
        adj_pipes: list[set[int]] = [set() for _ in range(m)]
        for coef_map, _, _ in base_z_rows:
            p_set = {jv // 2 for jv in coef_map}
            if len(p_set) >= 2:
                p_list = list(p_set)
                for p_a in p_list:
                    adj_pipes[p_a].update(p_b for p_b in p_list if p_b != p_a)
        for u_i, l_i, _, _, _ in fixed_crossings:
            adj_pipes[u_i].add(l_i)
            adj_pipes[l_i].add(u_i)
        for u_i, l_i, _, _, _, _ in ambig_disjunctions:
            adj_pipes[u_i].add(l_i)
            adj_pipes[l_i].add(u_i)

        visited_p = [False] * m
        components: list[list[int]] = []
        for p_start in range(m):
            if visited_p[p_start]:
                continue
            visited_p[p_start] = True
            comp = [p_start]
            q_i = 0
            while q_i < len(comp):
                cur_p = comp[q_i]
                q_i += 1
                for nb_p in sorted(adj_pipes[cur_p]):
                    if not visited_p[nb_p]:
                        visited_p[nb_p] = True
                        comp.append(nb_p)
            comp.sort()
            components.append(comp)

        z_global = [0.0] * n_vars
        used_backend = "scipy_highs" if prefer_scipy else "pure_python_dual_simplex"
        total_pivots = 0

        for comp_pipes in components:
            comp_set = set(comp_pipes)
            local_vars: list[int] = []
            g2l: dict[int, int] = {}
            for p_idx in comp_pipes:
                for gv in (2 * p_idx, 2 * p_idx + 1):
                    g2l[gv] = len(local_vars)
                    local_vars.append(gv)
            n_loc = len(local_vars)
            c_loc = [c_y[gv] for gv in local_vars]
            u_loc = [u_bounds[gv] for gv in local_vars]

            comp_base_rows = [
                (r[0], r[1])
                for r in base_z_rows
                if all((jv // 2) in comp_set for jv in r[0])
            ]
            comp_fixed = [
                fc for fc in fixed_crossings if fc[0] in comp_set and fc[1] in comp_set
            ]
            comp_ambig = [
                ad for ad in ambig_disjunctions if ad[0] in comp_set and ad[1] in comp_set
            ]

            # Pre-filter / bound-propagate ambiguous disjunctions & compute per-disjunction slack windows
            forced_assign: dict[int, int] = {}
            pair_min_slack: list[float] = [0.0] * len(comp_ambig)
            for k_loc, (_ui, _li, br0, br1, _rtu, _rtl) in enumerate(comp_ambig):
                slack_0 = min(
                    ((1.0 - tu) * u_bounds[2 * u_q] + tu * u_bounds[2 * u_q + 1])
                    - ((1.0 - tl) * l_bounds[2 * l_q] + tl * l_bounds[2 * l_q + 1])
                    - req_q
                    for u_q, l_q, tu, tl, req_q in br0
                )
                slack_1 = min(
                    ((1.0 - tu) * u_bounds[2 * u_q] + tu * u_bounds[2 * u_q + 1])
                    - ((1.0 - tl) * l_bounds[2 * l_q] + tl * l_bounds[2 * l_q + 1])
                    - req_q
                    for u_q, l_q, tu, tl, req_q in br1
                )
                can_0 = slack_0 >= -1e-6
                can_1 = slack_1 >= -1e-6
                if not can_0 and not can_1:
                    return {
                        "feasible": False,
                        "best_z": None,
                        "solver_backend": used_backend,
                        "pivot_count": total_pivots,
                        "constraint_counts": {},
                    }
                if can_0 and not can_1:
                    forced_assign[k_loc] = 0
                elif can_1 and not can_0:
                    forced_assign[k_loc] = 1
                pair_min_slack[k_loc] = min(max(0.0, slack_0), max(0.0, slack_1))

            # Exact Spatial Mutual-Clique Infeasibility Certificate (< 0.2 ms):
            # If k >= 3 non-vertical pipes form a mutual crossing clique whose total Z window cannot fit all k layers
            # under any valid vertical permutation, certify global component infeasibility in O(2^k * k^2) before B&B!
            if len(comp_pipes) >= 3 and (len(comp_ambig) + len(comp_fixed)) >= 3:
                pair_rep_info: dict[tuple[int, int], tuple[float, float, float, float, bool, bool]] = {}
                cross_nb: dict[int, set[int]] = {p_i: set() for p_i in comp_pipes if not p_records[p_i]["is_vertical"]}
                for u_f, l_f, tu_f, tl_f, req_f in comp_fixed:
                    if u_f in cross_nb and l_f in cross_nb:
                        p_lo, p_hi = (u_f, l_f) if u_f < l_f else (l_f, u_f)
                        if (p_lo, p_hi) not in pair_rep_info:
                            cross_nb[p_lo].add(p_hi)
                            cross_nb[p_hi].add(p_lo)
                            if u_f == p_lo:
                                pair_rep_info[(p_lo, p_hi)] = (tu_f, tl_f, req_f, 0.0, True, False)
                            else:
                                pair_rep_info[(p_lo, p_hi)] = (tl_f, tu_f, 0.0, req_f, False, True)
                for k_loc, (u_a, l_a, br0, br1, r_tu, r_tl) in enumerate(comp_ambig):
                    if u_a in cross_nb and l_a in cross_nb:
                        p_lo, p_hi = (u_a, l_a) if u_a < l_a else (l_a, u_a)
                        if (p_lo, p_hi) not in pair_rep_info:
                            cross_nb[p_lo].add(p_hi)
                            cross_nb[p_hi].add(p_lo)
                            req0 = br0[0][4]
                            req1 = br1[0][4]
                            f_bit = forced_assign.get(k_loc)
                            allow0 = f_bit != 1
                            allow1 = f_bit != 0
                            if u_a == p_lo:
                                pair_rep_info[(p_lo, p_hi)] = (r_tu, r_tl, req0, req1, allow0, allow1)
                            else:
                                pair_rep_info[(p_lo, p_hi)] = (r_tl, r_tu, req1, req0, allow1, allow0)

                max_dz_pipe: dict[int, float] = {}
                for p_i in cross_nb:
                    pr_i = p_records[p_i]
                    bound_dz = max(
                        abs(u_bounds[2 * p_i + 1] - l_bounds[2 * p_i]),
                        abs(u_bounds[2 * p_i] - l_bounds[2 * p_i + 1]),
                    )
                    if pr_i["pressure_pipe"]:
                        min_fdz_i = max(
                            0.0,
                            l_bounds[2 * p_i] - u_bounds[2 * p_i + 1],
                            l_bounds[2 * p_i + 1] - u_bounds[2 * p_i],
                        )
                        max_dz_pipe[p_i] = min(bound_dz, max(0.25, 0.04 * pr_i["length_m"], min_fdz_i + 1.0e-4))
                    else:
                        max_dz_pipe[p_i] = max(0.0, u_bounds[2 * p_i] - l_bounds[2 * p_i + 1])

                def _clique_is_infeasible(cliq: list[int]) -> bool:
                    kc = len(cliq)
                    t_mid_c: list[float] = [0.0] * kc
                    delta_c: list[float] = [0.0] * kc
                    lk_c: list[float] = [0.0] * kc
                    uk_c: list[float] = [0.0] * kc
                    for idx_c, p_c in enumerate(cliq):
                        ts_p: list[float] = []
                        for idx_o, p_o in enumerate(cliq):
                            if idx_c == idx_o:
                                continue
                            if p_c < p_o:
                                ts_p.append(pair_rep_info[(p_c, p_o)][0])
                            else:
                                ts_p.append(pair_rep_info[(p_o, p_c)][1])
                        t_lo, t_hi = min(ts_p), max(ts_p)
                        tm = 0.5 * (t_lo + t_hi)
                        t_mid_c[idx_c] = tm
                        delta_c[idx_c] = 0.5 * (t_hi - t_lo) * max_dz_pipe[p_c]
                        lk_c[idx_c] = (1.0 - tm) * l_bounds[2 * p_c] + tm * l_bounds[2 * p_c + 1]
                        uk_c[idx_c] = (1.0 - tm) * u_bounds[2 * p_c] + tm * u_bounds[2 * p_c + 1]

                    allow_mat = [[False] * kc for _ in range(kc)]
                    sep_mat = [[0.0] * kc for _ in range(kc)]
                    for i_c in range(kc):
                        for j_c in range(i_c + 1, kc):
                            pa_c, pb_c = cliq[i_c], cliq[j_c]
                            if pa_c < pb_c:
                                _, _, rq_ab, rq_ba, al_ab, al_ba = pair_rep_info[(pa_c, pb_c)]
                            else:
                                _, _, rq_ba, rq_ab, al_ba, al_ab = pair_rep_info[(pb_c, pa_c)]
                            s_ab = rq_ab - delta_c[i_c] - delta_c[j_c]
                            s_ba = rq_ba - delta_c[i_c] - delta_c[j_c]
                            if (al_ab and s_ab <= 1e-6) or (al_ba and s_ba <= 1e-6):
                                return False
                            allow_mat[i_c][j_c] = al_ab
                            sep_mat[i_c][j_c] = s_ab
                            allow_mat[j_c][i_c] = al_ba
                            sep_mat[j_c][i_c] = s_ba

                    n_masks = 1 << kc
                    inf_v = float("inf")
                    dp_c = [[inf_v] * kc for _ in range(n_masks)]
                    for i_c in range(kc):
                        if lk_c[i_c] <= uk_c[i_c] + 1e-6:
                            dp_c[1 << i_c][i_c] = lk_c[i_c]
                    for mask in range(1, n_masks):
                        row_m = dp_c[mask]
                        for last_i in range(kc):
                            cur_z = row_m[last_i]
                            if cur_z == inf_v:
                                continue
                            for nxt_i in range(kc):
                                if mask & (1 << nxt_i):
                                    continue
                                # nxt_i placed above all elements currently in `mask`
                                ok_all = True
                                for prev_i in range(kc):
                                    if (mask & (1 << prev_i)) and not allow_mat[nxt_i][prev_i]:
                                        ok_all = False
                                        break
                                if not ok_all:
                                    continue
                                cand_z = max(lk_c[nxt_i], cur_z + sep_mat[nxt_i][last_i])
                                if cand_z <= uk_c[nxt_i] + 1e-5:
                                    nmask = mask | (1 << nxt_i)
                                    if cand_z < dp_c[nmask][nxt_i]:
                                        dp_c[nmask][nxt_i] = cand_z
                    return min(dp_c[n_masks - 1]) == inf_v

                # Enumerate maximal cliques of size 3..6 (bounded to <= 64 checks)
                cand_verts = sorted((p_i for p_i, nbs in cross_nb.items() if len(nbs) >= 2), key=lambda x: -len(cross_nb[x]))
                checked_cliques = [0]

                def _bk_search(r_set: list[int], p_set_bk: set[int], x_set_bk: set[int]) -> bool:
                    if checked_cliques[0] >= 64:
                        return False
                    if len(r_set) >= 3:
                        checked_cliques[0] += 1
                        if _clique_is_infeasible(r_set):
                            return True
                        if len(r_set) >= 6:
                            return False
                    if not p_set_bk and not x_set_bk:
                        return False
                    if len(r_set) + len(p_set_bk) < 3:
                        return False
                    u_piv = max(p_set_bk | x_set_bk, key=lambda v: len(p_set_bk & cross_nb[v]))
                    for v_cand in sorted(p_set_bk - cross_nb[u_piv]):
                        v_nbs = cross_nb[v_cand]
                        if _bk_search(r_set + [v_cand], p_set_bk & v_nbs, x_set_bk & v_nbs):
                            return True
                        p_set_bk.remove(v_cand)
                        x_set_bk.add(v_cand)
                    return False

                if cand_verts and _bk_search([], set(cand_verts), set()):
                    return {
                        "feasible": False,
                        "best_z": None,
                        "solver_backend": used_backend,
                        "pivot_count": total_pivots,
                        "constraint_counts": {},
                    }

            # Precompute triangle degree & pipe-sharing adjacency among `comp_ambig` for Conflict-Driven / First-Fail branching
            ambig_nb_p: dict[int, set[int]] = {}
            pipe_to_ambig: dict[int, list[int]] = {}
            for k_loc, (u_i, l_i, _, _, _, _) in enumerate(comp_ambig):
                ambig_nb_p.setdefault(u_i, set()).add(l_i)
                ambig_nb_p.setdefault(l_i, set()).add(u_i)
                pipe_to_ambig.setdefault(u_i, []).append(k_loc)
                pipe_to_ambig.setdefault(l_i, []).append(k_loc)
            pair_tri_deg: list[int] = [
                len(ambig_nb_p.get(u_i, set()) & ambig_nb_p.get(l_i, set()))
                for u_i, l_i, _, _, _, _ in comp_ambig
            ]
            conflict_weight: list[float] = [0.0] * len(comp_ambig)

            try:
                import numpy as np_bnb  # type: ignore
            except Exception:
                np_bnb = None  # type: ignore[assignment]

            has_scipy_linprog = False
            if prefer_scipy:
                try:
                    from scipy.optimize import linprog as _scipy_lp_chk  # type: ignore

                    has_scipy_linprog = _scipy_lp_chk is not None
                except Exception:
                    has_scipy_linprog = False

            c_loc_arr = np_bnb.maximum(0.0, np_bnb.asarray(c_loc, dtype=np_bnb.float64)) if np_bnb is not None else None
            u_loc_arr = np_bnb.asarray(u_loc, dtype=np_bnb.float64) if np_bnb is not None else None

            # Lazy cache for sparse y-space branch rows (avoids building unused branches on dense grids)
            branch_sparse_y: dict[tuple[int, int], list[tuple[list[tuple[int, float]], float]]] = {}

            def _get_branch_sparse_y(k_a_req: int, bit_req: int) -> list[tuple[list[tuple[int, float]], float]]:
                key_br = (k_a_req, bit_req)
                cached_br = branch_sparse_y.get(key_br)
                if cached_br is not None:
                    return cached_br
                _, _, br0_p, br1_p, _, _ = comp_ambig[k_a_req]
                br_p = br1_p if bit_req == 1 else br0_p
                sp_rows_p: list[tuple[list[tuple[int, float]], float]] = []
                for u_q, l_q, tu, tl, req_q in br_p:
                    coef_map_p, beta_p = _ineq_row(u_q, l_q, tu, tl, req_q)
                    terms_p: list[tuple[int, float]] = []
                    au_sum_p = 0.0
                    for g_var, a_val in coef_map_p.items():
                        terms_p.append((g2l[g_var], -a_val))
                        au_sum_p += a_val * u_bounds[g_var]
                    sp_rows_p.append((terms_p, beta_p - au_sum_p))
                branch_sparse_y[key_br] = sp_rows_p
                return sp_rows_p

            def _solve_local_assign_with_state(
                assign: Mapping[int, int],
            ) -> tuple[list[float] | None, float, str, int, tuple[Any, Any, Any] | None]:
                z_rows_loc: list[tuple[dict[int, float], float]] = list(comp_base_rows)
                for u_i, l_i, tu, tl, req_f in comp_fixed:
                    z_rows_loc.append(_ineq_row(u_i, l_i, tu, tl, req_f))
                if np_bnb is not None and not has_scipy_linprog:
                    n_base_r = len(z_rows_loc)
                    n_extra_r = sum(len(_get_branch_sparse_y(k_a, bit_v)) for k_a, bit_v in assign.items())
                    p_tot_loc = n_base_r + n_extra_r
                    a_y_arr = np_bnb.zeros((p_tot_loc, n_loc), dtype=np_bnb.float64)
                    b_y_arr = np_bnb.empty(p_tot_loc, dtype=np_bnb.float64)
                    for r_idx, (coef_map, beta) in enumerate(z_rows_loc):
                        au_sum = 0.0
                        for g_var, a_val in coef_map.items():
                            a_y_arr[r_idx, g2l[g_var]] = -a_val
                            au_sum += a_val * u_bounds[g_var]
                        b_y_arr[r_idx] = beta - au_sum
                    cur_r = n_base_r
                    for k_a, bit_v in assign.items():
                        for terms_p, b_val_p in _get_branch_sparse_y(k_a, bit_v):
                            for l_var, ay_v in terms_p:
                                a_y_arr[cur_r, l_var] = ay_v
                            b_y_arr[cur_r] = b_val_p
                            cur_r += 1
                    y_s, obj_s, piv_s, st_s = _solve_short_tableau_with_state_numpy(
                        np_bnb, c_loc, a_y_arr, b_y_arr
                    )
                    return y_s, obj_s, "pure_python_dual_simplex", piv_s, st_s

                for k_a, bit_v in assign.items():
                    _, _, br0, br1, _, _ = comp_ambig[k_a]
                    chosen_br = br1 if bit_v == 1 else br0
                    for u_q, l_q, tu, tl, req_q in chosen_br:
                        z_rows_loc.append(_ineq_row(u_q, l_q, tu, tl, req_q))
                a_y_loc: list[list[float]] = []
                b_y_loc: list[float] = []
                for coef_map, beta in z_rows_loc:
                    row_y = [0.0] * n_loc
                    au_sum = 0.0
                    for g_var, a_val in coef_map.items():
                        row_y[g2l[g_var]] = -a_val
                        au_sum += a_val * u_bounds[g_var]
                    a_y_loc.append(row_y)
                    b_y_loc.append(beta - au_sum)
                y_sc, obj_sc, bk_sc, piv_sc = _solve_bound_shifted_lp(
                    c_loc, a_y_loc, b_y_loc, prefer_scipy=prefer_scipy
                )
                return y_sc, obj_sc, bk_sc, piv_sc, None

            # Precompile vectorized disjunction-violation index arrays when NumPy is available
            n_amb_loc = len(comp_ambig)
            vec_disj_data: tuple[Any, ...] | None = None
            if np_bnb is not None and n_amb_loc > 0:
                d0_k: list[int] = []
                d0_u0: list[int] = []
                d0_u1: list[int] = []
                d0_l0: list[int] = []
                d0_l1: list[int] = []
                d0_tu: list[float] = []
                d0_tl: list[float] = []
                d0_rq: list[float] = []
                d1_k: list[int] = []
                d1_u0: list[int] = []
                d1_u1: list[int] = []
                d1_l0: list[int] = []
                d1_l1: list[int] = []
                d1_tu: list[float] = []
                d1_tl: list[float] = []
                d1_rq: list[float] = []
                single_0 = True
                single_1 = True
                for k_loc_v, (_ui_v, _li_v, br0_v, br1_v, _rtu_v, _rtl_v) in enumerate(comp_ambig):
                    if len(br0_v) != 1:
                        single_0 = False
                    if len(br1_v) != 1:
                        single_1 = False
                    for u_q, l_q, tu, tl, req_q in br0_v:
                        d0_k.append(k_loc_v)
                        d0_u0.append(g2l[2 * u_q])
                        d0_u1.append(g2l[2 * u_q + 1])
                        d0_l0.append(g2l[2 * l_q])
                        d0_l1.append(g2l[2 * l_q + 1])
                        d0_tu.append(tu)
                        d0_tl.append(tl)
                        d0_rq.append(req_q)
                    for u_q, l_q, tu, tl, req_q in br1_v:
                        d1_k.append(k_loc_v)
                        d1_u0.append(g2l[2 * u_q])
                        d1_u1.append(g2l[2 * u_q + 1])
                        d1_l0.append(g2l[2 * l_q])
                        d1_l1.append(g2l[2 * l_q + 1])
                        d1_tu.append(tu)
                        d1_tl.append(tl)
                        d1_rq.append(req_q)
                vec_disj_data = (
                    single_0,
                    np_bnb.asarray(d0_k, dtype=np_bnb.int64),
                    np_bnb.asarray(d0_u0, dtype=np_bnb.int64),
                    np_bnb.asarray(d0_u1, dtype=np_bnb.int64),
                    np_bnb.asarray(d0_l0, dtype=np_bnb.int64),
                    np_bnb.asarray(d0_l1, dtype=np_bnb.int64),
                    np_bnb.asarray(d0_tu, dtype=np_bnb.float64),
                    np_bnb.asarray(d0_tl, dtype=np_bnb.float64),
                    np_bnb.asarray(d0_rq, dtype=np_bnb.float64),
                    single_1,
                    np_bnb.asarray(d1_k, dtype=np_bnb.int64),
                    np_bnb.asarray(d1_u0, dtype=np_bnb.int64),
                    np_bnb.asarray(d1_u1, dtype=np_bnb.int64),
                    np_bnb.asarray(d1_l0, dtype=np_bnb.int64),
                    np_bnb.asarray(d1_l1, dtype=np_bnb.int64),
                    np_bnb.asarray(d1_tu, dtype=np_bnb.float64),
                    np_bnb.asarray(d1_tl, dtype=np_bnb.float64),
                    np_bnb.asarray(d1_rq, dtype=np_bnb.float64),
                    np_bnb.asarray([2.5 / (0.12 + s_v) + 1.5 * float(t_v) for s_v, t_v in zip(pair_min_slack, pair_tri_deg)], dtype=np_bnb.float64),
                )

            def _violated_local_disjunctions(y_vec_loc: Sequence[float], assign: Mapping[int, int]) -> list[int]:
                if vec_disj_data is not None and np_bnb is not None and u_loc_arr is not None:
                    (
                        s0_flag, k0_a, u00_a, u01_a, l00_a, l01_a, tu0_a, tl0_a, rq0_a,
                        s1_flag, k1_a, u10_a, u11_a, l10_a, l11_a, tu1_a, tl1_a, rq1_a,
                        static_prio_a,
                    ) = vec_disj_data
                    z_arr = u_loc_arr - np_bnb.asarray(y_vec_loc, dtype=np_bnb.float64)
                    v0_raw = rq0_a - (
                        ((1.0 - tu0_a) * z_arr[u00_a] + tu0_a * z_arr[u01_a])
                        - ((1.0 - tl0_a) * z_arr[l00_a] + tl0_a * z_arr[l01_a])
                    )
                    if s0_flag:
                        rem0_a = np_bnb.maximum(0.0, v0_raw)
                    else:
                        rem0_a = np_bnb.zeros(n_amb_loc, dtype=np_bnb.float64)
                        np_bnb.maximum.at(rem0_a, k0_a, v0_raw)

                    v1_raw = rq1_a - (
                        ((1.0 - tu1_a) * z_arr[u10_a] + tu1_a * z_arr[u11_a])
                        - ((1.0 - tl1_a) * z_arr[l10_a] + tl1_a * z_arr[l11_a])
                    )
                    if s1_flag:
                        rem1_a = np_bnb.maximum(0.0, v1_raw)
                    else:
                        rem1_a = np_bnb.zeros(n_amb_loc, dtype=np_bnb.float64)
                        np_bnb.maximum.at(rem1_a, k1_a, v1_raw)

                    best_rem_a = np_bnb.minimum(rem0_a, rem1_a)
                    if assign:
                        best_rem_a[list(assign.keys())] = 0.0
                    viol_idx = np_bnb.flatnonzero(best_rem_a > 1.0e-5)
                    if viol_idx.size == 0:
                        return []
                    scored_v: list[tuple[float, float, int]] = []
                    for kv_int in viol_idx.tolist():
                        b_rem = float(best_rem_a[kv_int])
                        prio_v = 4.0 * conflict_weight[kv_int] + float(static_prio_a[kv_int]) + b_rem
                        scored_v.append((-prio_v, -b_rem, kv_int))
                    scored_v.sort()
                    return [kv for _, _, kv in scored_v]

                z_map = {gv: u_loc[li] - y_vec_loc[li] for li, gv in enumerate(local_vars)}
                scored_viols: list[tuple[float, float, int]] = []
                for k_loc, (_u_i, _l_i, br0, br1, _rtu, _rtl) in enumerate(comp_ambig):
                    if k_loc in assign:
                        continue
                    rem_0 = max(
                        0.0,
                        *(
                            req_q
                            - (
                                ((1.0 - tu) * z_map[2 * u_q] + tu * z_map[2 * u_q + 1])
                                - ((1.0 - tl) * z_map[2 * l_q] + tl * z_map[2 * l_q + 1])
                            )
                            for u_q, l_q, tu, tl, req_q in br0
                        ),
                    )
                    rem_1 = max(
                        0.0,
                        *(
                            req_q
                            - (
                                ((1.0 - tu) * z_map[2 * u_q] + tu * z_map[2 * u_q + 1])
                                - ((1.0 - tl) * z_map[2 * l_q] + tl * z_map[2 * l_q + 1])
                            )
                            for u_q, l_q, tu, tl, req_q in br1
                        ),
                    )
                    best_rem = min(rem_0, rem_1)
                    if best_rem > 1.0e-5:
                        prio = (
                            4.0 * conflict_weight[k_loc]
                            + 2.5 / (0.12 + pair_min_slack[k_loc])
                            + 1.5 * float(pair_tri_deg[k_loc])
                            + best_rem
                        )
                        scored_viols.append((-prio, -best_rem, k_loc))
                scored_viols.sort()
                return [kv for _, _, kv in scored_viols]

            # Solve Root Relaxation LP for this component
            y_root, obj_root, bk_root, piv_root, state_root = _solve_local_assign_with_state(forced_assign)
            total_pivots += piv_root
            used_backend = bk_root
            if y_root is None:
                return {
                    "feasible": False,
                    "best_z": None,
                    "solver_backend": used_backend,
                    "pivot_count": total_pivots,
                    "constraint_counts": {},
                }

            root_viols = _violated_local_disjunctions(y_root, forced_assign)
            if not root_viols:
                best_y_loc: list[float] | None = y_root
            else:
                best_y_loc = None
                best_obj_loc = float("inf")
                open_heap: list[tuple[float, int, dict[int, int], list[float], tuple[Any, Any, Any] | None]] = []
                tie_seq = 0
                max_bnb_nodes = 64
                explored_nodes = 0

                # Fast 2-Tier Pipe-Rack Directional Layer Primal Heuristic for ultra-dense crossing grids
                # (`len(comp_ambig) > max_bnb_nodes`, e.g., 60-pipe 30x30 grid with 750+ crossings):
                # Straight pipes across a dense grid must separate into consistent directional tiers (N-S vs E-W).
                if len(comp_ambig) > max_bnb_nodes:
                    for ns_above_ew in (True, False):
                        tier_ranks: dict[int, tuple[int, int, int, float, int]] = {}
                        for p_h in comp_pipes:
                            pr_h = p_records[p_h]
                            is_ns_h = abs(pr_h["y2_m"] - pr_h["y1_m"]) > abs(pr_h["x2_m"] - pr_h["x1_m"])
                            tier_h = 1 if (is_ns_h == ns_above_ew) else 0
                            tier_ranks[p_h] = (
                                2 if pr_h["system_group"] == "potable" else (0 if pr_h["system_group"] == "sewage" and tier_h == 0 else 1),
                                tier_h,
                                1 if pr_h["pressure_pipe"] else 0,
                                -float(pr_h["dn_mm"]),
                                -p_h,
                            )
                        if any(tier_ranks[uf_h] < tier_ranks[lf_h] for uf_h, lf_h, _, _, _ in comp_fixed):
                            continue
                        heur_assign = dict(forced_assign)
                        for k_h, (ui_h, li_h, _b0_h, _b1_h, _, _) in enumerate(comp_ambig):
                            if k_h not in heur_assign:
                                heur_assign[k_h] = 0 if tier_ranks[ui_h] >= tier_ranks[li_h] else 1
                        y_heur, obj_heur, bk_heur, piv_heur, _ = _solve_local_assign_with_state(heur_assign)
                        total_pivots += piv_heur
                        used_backend = bk_heur
                        if y_heur is not None and obj_heur < best_obj_loc - 1e-7:
                            if not _violated_local_disjunctions(y_heur, heur_assign):
                                best_obj_loc = obj_heur
                                best_y_loc = y_heur
                                break

                # Plunging Dive + Conflict-Driven First-Fail Branch-and-Bound with Warm-Start Dual Basis
                cur_node: tuple[float, dict[int, int], list[float], tuple[Any, Any, Any] | None] | None = (
                    obj_root,
                    dict(forced_assign),
                    y_root,
                    state_root,
                )
                while cur_node is not None or open_heap:
                    if cur_node is None:
                        lb_h, _, ass_h, y_h, st_h = heapq.heappop(open_heap)
                        if lb_h >= best_obj_loc - 1e-7:
                            break
                        cur_node = (lb_h, ass_h, y_h, st_h)

                    node_obj, node_assign, node_y, node_state = cur_node
                    cur_node = None
                    if node_obj >= best_obj_loc - 1e-7:
                        continue

                    viols = _violated_local_disjunctions(node_y, node_assign)
                    if not viols:
                        best_obj_loc = node_obj
                        best_y_loc = node_y
                        continue

                    # Unconditional hard node budget: NEVER allow unbounded O(2^N) exploration on infeasible subnetworks!
                    if explored_nodes >= max_bnb_nodes:
                        break
                    explored_nodes += 1

                    k_branch = viols[0]
                    children_solved: list[tuple[float, dict[int, int], list[float], tuple[Any, Any, Any] | None]] = []
                    infeas_branches = 0
                    for bit_choice in (0, 1):
                        ch_assign = dict(node_assign)
                        ch_assign[k_branch] = bit_choice
                        if node_state is not None and np_bnb is not None and c_loc_arr is not None:
                            y_ch, obj_ch, piv_ch, st_ch, stalled_w = _warm_start_short_tableau_numpy(
                                np_bnb,
                                node_state,
                                _get_branch_sparse_y(k_branch, bit_choice),
                                c_loc_arr,
                            )
                            total_pivots += piv_ch
                            if stalled_w:
                                y_ch, obj_ch, bk_ch, piv_fb, st_ch = _solve_local_assign_with_state(ch_assign)
                                total_pivots += piv_fb
                                used_backend = bk_ch
                        else:
                            y_ch, obj_ch, bk_ch, piv_ch, st_ch = _solve_local_assign_with_state(ch_assign)
                            total_pivots += piv_ch
                            used_backend = bk_ch
                        if y_ch is None:
                            infeas_branches += 1
                        elif obj_ch < best_obj_loc - 1e-7:
                            children_solved.append((obj_ch, ch_assign, y_ch, st_ch))

                    if infeas_branches > 0:
                        conflict_weight[k_branch] += 2.0 * float(infeas_branches)
                        ub_p, lb_p = comp_ambig[k_branch][0], comp_ambig[k_branch][1]
                        for nb_k in (*pipe_to_ambig.get(ub_p, ()), *pipe_to_ambig.get(lb_p, ())):
                            if nb_k in node_assign:
                                conflict_weight[nb_k] += 0.75

                    if not children_solved:
                        continue
                    children_solved.sort(key=lambda it: it[0])

                    if best_y_loc is None:
                        # Dive immediately into best child to secure a clash-free incumbent fast; push sibling to heap
                        cur_node = children_solved[0]
                        for sib_obj, sib_ass, sib_y, sib_st in children_solved[1:]:
                            tie_seq += 1
                            heapq.heappush(open_heap, (sib_obj, tie_seq, sib_ass, sib_y, sib_st))
                    else:
                        for ch_obj, ch_ass, ch_y, ch_st in children_solved:
                            tie_seq += 1
                            heapq.heappush(open_heap, (ch_obj, tie_seq, ch_ass, ch_y, ch_st))

            if best_y_loc is None:
                return {
                    "feasible": False,
                    "best_z": None,
                    "solver_backend": used_backend,
                    "pivot_count": total_pivots,
                    "constraint_counts": {},
                }

            for li, gv in enumerate(local_vars):
                z_global[gv] = u_loc[li] - best_y_loc[li]

        return {
            "feasible": True,
            "best_z": z_global,
            "solver_backend": used_backend,
            "pivot_count": total_pivots,
            "constraint_counts": {
                "variables": n_vars,
                "gb50014_slope_constraints": slope_constraint_cnt,
                "manhole_drop_crown_constraints": manhole_constraint_cnt,
                "cover_depth_bounds": cover_constraint_cnt,
                "gb50289_sanitary_crossings": fixed_pair_count,
                "general_crossings": len(ambig_disjunctions),
            },
        }

    p_records = _build_pipe_records(raw_pipes)
    bnb_res = _solve_bnb_for_records(p_records)

    def _materialize_pipes(recs: Sequence[dict[str, Any]], z_vec: Sequence[float]) -> list[dict[str, Any]]:
        out_p: list[dict[str, Any]] = []
        for e, pr in enumerate(recs):
            z1_v = round(z_vec[2 * e], 4)
            z2_v = round(z_vec[2 * e + 1], 4)
            out_p.append(
                {
                    **pr["orig"],
                    "id": pr["id"],
                    "pipe_id": pr["id"],
                    "system": pr["system"],
                    "dn_mm": round(pr["dn_mm"], 1) if pr["dn_mm"] % 1 else int(pr["dn_mm"]),
                    "pressure_pipe": pr["pressure_pipe"],
                    "x1_m": round(pr["x1_m"], 3),
                    "y1_m": round(pr["y1_m"], 3),
                    "z1_invert_m": z1_v,
                    "x2_m": round(pr["x2_m"], 3),
                    "y2_m": round(pr["y2_m"], 3),
                    "z2_invert_m": z2_v,
                }
            )
        return out_p

    post_audit: dict[str, Any] | None = None
    if bnb_res["feasible"] and bnb_res["best_z"] is not None:
        cand_pipes = _materialize_pipes(p_records, bnb_res["best_z"])
        post_audit = audit_wwtp_yard_piping_3d(
            cand_pipes,
            tanks=tanks_raw,
            min_vertical_clearance_m=min_v_clear,
            min_horizontal_clearance_m=min_h_clear,
            min_gravity_slope_permille=min_slope_floor,
            ground_elevation_m=ground_m,
            min_cover_depth_m=cover_min,
            original_pipes=raw_pipes,
            expected_joints=orig_shared_joints,
        )

    # Parallel & Shallow-Angle (`<= 21 deg`, `sin <= 0.36`) Trench Corridor Lane Separation with
    # Vertical-Riser Obstacle Avoidance (`R13-P1-13`) and Shared-Joint Topology Conservation (`R13-P0-6`):
    #   1) Z-only LP/B&B is always attempted first above (zero lateral teleportation when Z-separable).
    #   2) If Z-only is infeasible or clashes, shift secondary corridor pipe(s) into clash-free parallel trench lanes
    #      while either synchronously adjusting unpinned connected branch endpoints OR synthesizing clash-free
    #      dogleg transition segments (`{id}-CONN1/2`) so no shared joint is ever torn open!
    SHALLOW_SIN_MAX = 0.36
    needs_corridor_lane = (not bnb_res["feasible"]) or (
        post_audit is not None
        and any(
            iss.get("code") in {"PIPE_COLLINEAR_CLEARANCE_LOW", "PIPE_HORIZONTAL_CLEARANCE_LOW", "PIPE_3D_CLASH"}
            for iss in post_audit.get("issues", ())
        )
    )
    if needs_corridor_lane and len(p_records) >= 2:
        def _corridor_capsule_span_top(
            ax1: float,
            ay1: float,
            ax2: float,
            ay2: float,
            bx1: float,
            by1: float,
            bx2: float,
            by2: float,
            radius: float,
        ) -> tuple[float, float] | None:
            lb_t = math.hypot(bx2 - bx1, by2 - by1)
            spans_t: list[tuple[float, float]] = []
            if lb_t > 1e-9:
                ux_bt, uy_bt = (bx2 - bx1) / lb_t, (by2 - by1) / lb_t
                nx_bt, ny_bt = -uy_bt, ux_bt
                dax_t, day_t = ax2 - ax1, ay2 - ay1
                fx_t, fy_t = ax1 - bx1, ay1 - by1
                dp0_t = fx_t * nx_bt + fy_t * ny_bt
                dp1_t = dp0_t + dax_t * nx_bt + day_t * ny_bt
                ql0_t = fx_t * ux_bt + fy_t * uy_bt
                ql1_t = ql0_t + dax_t * ux_bt + day_t * uy_bt
                sp_st = _clip_linear_band_1d(dp0_t, dp1_t, lo=-radius, hi=radius, t_bounds=(0.0, 1.0))
                if sp_st is not None:
                    sp_st = _clip_linear_band_1d(ql0_t, ql1_t, lo=0.0, hi=lb_t, t_bounds=sp_st)
                if sp_st is not None:
                    spans_t.append(sp_st)
            c0_t = _segment_circle_clip_2d(ax1, ay1, ax2, ay2, bx1, by1, radius)
            if c0_t is not None:
                spans_t.append(c0_t)
            c1_t = _segment_circle_clip_2d(ax1, ay1, ax2, ay2, bx2, by2, radius)
            if c1_t is not None:
                spans_t.append(c1_t)
            if not spans_t:
                return None
            return min(s[0] for s in spans_t), max(s[1] for s in spans_t)

        def _shares_manhole_or_elbow(pa_c: Mapping[str, Any], pb_c: Mapping[str, Any]) -> bool:
            if pa_c["pressure_pipe"] != pb_c["pressure_pipe"] or pa_c["system_group"] != pb_c["system_group"]:
                return False
            ov_sh = _segment_collinear_overlap_2d(
                pa_c["x1_m"], pa_c["y1_m"], pa_c["x2_m"], pa_c["y2_m"],
                pb_c["x1_m"], pb_c["y1_m"], pb_c["x2_m"], pb_c["y2_m"],
            )
            if ov_sh is not None and ov_sh["overlap_length_m"] > 0.25:
                return False
            ep_tol_c = 0.02 if pa_c["pressure_pipe"] else 0.25
            return min(
                math.hypot(pa_c["x1_m"] - pb_c["x1_m"], pa_c["y1_m"] - pb_c["y1_m"]),
                math.hypot(pa_c["x1_m"] - pb_c["x2_m"], pa_c["y1_m"] - pb_c["y2_m"]),
                math.hypot(pa_c["x2_m"] - pb_c["x1_m"], pa_c["y2_m"] - pb_c["y1_m"]),
                math.hypot(pa_c["x2_m"] - pb_c["x2_m"], pa_c["y2_m"] - pb_c["y2_m"]),
            ) <= ep_tol_c

        conn_deg = [0] * len(p_records)
        for i_c in range(len(p_records)):
            conn_deg[i_c] = len(orig_joint_by_idx.get(i_c, ()))
        for i_c in range(len(p_records)):
            for j_c in range(i_c + 1, len(p_records)):
                if _shares_manhole_or_elbow(p_records[i_c], p_records[j_c]):
                    conn_deg[i_c] = max(conn_deg[i_c], 1)
                    conn_deg[j_c] = max(conn_deg[j_c], 1)

        corridor_pairs: list[tuple[int, int, bool]] = []
        for a_i in range(len(p_records)):
            pa_r = p_records[a_i]
            if pa_r["is_vertical"]:
                continue
            for b_i in range(a_i + 1, len(p_records)):
                pb_r = p_records[b_i]
                if pb_r["is_vertical"] or _shares_manhole_or_elbow(pa_r, pb_r):
                    continue
                if any(nb_j == b_i for _, nb_j, _, _, _ in orig_joint_by_idx.get(a_i, ())):
                    continue
                od_h = 0.5 * (pa_r["outer_d_m"] + pb_r["outer_d_m"])
                ov_r = _segment_collinear_overlap_2d(
                    pa_r["x1_m"], pa_r["y1_m"], pa_r["x2_m"], pa_r["y2_m"],
                    pb_r["x1_m"], pb_r["y1_m"], pb_r["x2_m"], pb_r["y2_m"],
                )
                if ov_r is not None and (ov_r["perp_dist_m"] - od_h) < min_h_clear - 1e-6:
                    corridor_pairs.append((a_i, b_i, True))
                    continue
                la_r, lb_r = pa_r["length_m"], pb_r["length_m"]
                if la_r > 1e-6 and lb_r > 1e-6:
                    sin_ang = abs(
                        (pa_r["x2_m"] - pa_r["x1_m"]) * (pb_r["y2_m"] - pb_r["y1_m"])
                        - (pa_r["y2_m"] - pa_r["y1_m"]) * (pb_r["x2_m"] - pb_r["x1_m"])
                    ) / (la_r * lb_r)
                    if sin_ang <= SHALLOW_SIN_MAX:
                        _, _, d2d_r = _closest_points_segments_nd(
                            (pa_r["x1_m"], pa_r["y1_m"]),
                            (pa_r["x2_m"], pa_r["y2_m"]),
                            (pb_r["x1_m"], pb_r["y1_m"]),
                            (pb_r["x2_m"], pb_r["y2_m"]),
                        )
                        if (d2d_r - od_h) < min_h_clear - 1e-6:
                            r_req_xy = od_h + min_h_clear
                            sp_ar = _corridor_capsule_span_top(
                                pa_r["x1_m"], pa_r["y1_m"], pa_r["x2_m"], pa_r["y2_m"],
                                pb_r["x1_m"], pb_r["y1_m"], pb_r["x2_m"], pb_r["y2_m"],
                                r_req_xy,
                            )
                            sp_br = _corridor_capsule_span_top(
                                pb_r["x1_m"], pb_r["y1_m"], pb_r["x2_m"], pb_r["y2_m"],
                                pa_r["x1_m"], pa_r["y1_m"], pa_r["x2_m"], pa_r["y2_m"],
                                r_req_xy,
                            )
                            if sp_ar is not None and sp_br is not None:
                                corridor_pairs.append((a_i, b_i, False))

        if corridor_pairs:
            lane_pipes = [dict(p) for p in raw_pipes]
            lane_recs = _build_pipe_records(lane_pipes)
            shifted_indices: set[int] = set()
            anchor_indices: set[int] = set()
            mono_z_pairs: list[tuple[int, int]] = []
            has_shallow_skew = False

            def _seg_hits_tank(sx1: float, sy1: float, sx2: float, sy2: float, od_seg: float) -> bool:
                pad_t = 0.5 * od_seg + 0.2
                for tk in parsed_tanks:
                    if tk["shape"] == "circular":
                        if _segment_circle_clip_2d(sx1, sy1, sx2, sy2, tk["cx_m"], tk["cy_m"], tk["r_m"] + pad_t) is not None:
                            return True
                    else:
                        if _segment_rect_clip_2d(
                            sx1, sy1, sx2, sy2,
                            tk["bbox"][0] - pad_t, tk["bbox"][1] - pad_t,
                            tk["bbox"][2] + pad_t, tk["bbox"][3] + pad_t,
                        ) is not None:
                            return True
                return False

            def _point_near_tank_wall(px_t: float, py_t: float) -> bool:
                for tk in parsed_tanks:
                    d_signed, _, _ = _tank_signed_dist_and_normal(tk, px_t, py_t)
                    if d_signed <= 0.35:
                        return True
                return False

            def _seg_hits_obstacle_pipe(
                sx1: float,
                sy1: float,
                sx2: float,
                sy2: float,
                od_seg: float,
                skip_set: set[int],
                *,
                allow_cross_set: set[int] | None = None,
            ) -> bool:
                ls_cand = max(1e-6, math.hypot(sx2 - sx1, sy2 - sy1))
                for o_idx, po in enumerate(lane_recs):
                    if o_idx in skip_set:
                        continue
                    r_env = 0.5 * (od_seg + po["outer_d_m"]) + min_h_clear
                    if po["is_vertical"]:
                        # R13-P1-13: Check vertical riser cylindrical clearance envelope!
                        if _segment_circle_clip_2d(sx1, sy1, sx2, sy2, po["x1_m"], po["y1_m"], r_env - 1e-6) is not None:
                            return True
                        continue
                    lo_p = po["length_m"]
                    if lo_p <= 1e-6:
                        continue
                    sin_o = abs((sx2 - sx1) * (po["y2_m"] - po["y1_m"]) - (sy2 - sy1) * (po["x2_m"] - po["x1_m"])) / (ls_cand * lo_p)
                    if sin_o <= SHALLOW_SIN_MAX:
                        _, _, d2d_o = _closest_points_segments_nd(
                            (sx1, sy1),
                            (sy1 if False else sx2, sy2),
                            (po["x1_m"], po["y1_m"]),
                            (po["x2_m"], po["y2_m"]),
                        )
                        if d2d_o < r_env - 1e-6:
                            return True
                    elif allow_cross_set is not None and o_idx not in allow_cross_set:
                        pass
                return False

            def _anchor_prio(idx_p: int) -> tuple[int, int, int, float, int, int, float, int]:
                pr_p = lane_recs[idx_p]
                raw_p = lane_pipes[idx_p]
                both_pinned = int(raw_p.get("fixed_z1_m") is not None and raw_p.get("fixed_z2_m") is not None)
                len_tier = int(pr_p["length_m"] // 8.0)
                return (
                    1 if idx_p in anchor_indices else 0,
                    1 if not pr_p["pressure_pipe"] else 0,
                    both_pinned,
                    pr_p["dn_mm"],
                    len_tier,
                    conn_deg[idx_p],
                    pr_p["length_m"],
                    -idx_p,
                )

            for a_i, b_i, is_collin in corridor_pairs:
                # Keep gravity / doubly-pinned / larger-DN / longer trunk pipe on primary centerline;
                # if shifting primary `move_idx` has no clash-free lane, try swapping `(stay_idx, move_idx)`!
                if a_i in shifted_indices and b_i not in shifted_indices:
                    cand_roles = [(b_i, a_i)]
                elif b_i in shifted_indices and a_i not in shifted_indices:
                    cand_roles = [(a_i, b_i)]
                elif _anchor_prio(a_i) >= _anchor_prio(b_i):
                    cand_roles = [(a_i, b_i), (b_i, a_i)]
                else:
                    cand_roles = [(b_i, a_i), (a_i, b_i)]

                if not is_collin:
                    has_shallow_skew = True

                for stay_idx, move_idx in cand_roles:
                    if move_idx in shifted_indices:
                        mono_z_pairs.append((stay_idx, move_idx))
                        anchor_indices.add(stay_idx)
                        break
                    pm = lane_recs[move_idx]
                    ps = lane_recs[stay_idx]
                    dx_s = ps["x2_m"] - ps["x1_m"]
                    dy_s = ps["y2_m"] - ps["y1_m"]
                    ls = max(1e-6, math.hypot(dx_s, dy_s))
                    ux_s, uy_s = dx_s / ls, dy_s / ls
                    nx_s, ny_s = -uy_s, ux_s
                    req_off = 0.5 * (ps["outer_d_m"] + pm["outer_d_m"]) + min_h_clear + 0.08
                    s_proj_1 = (pm["x1_m"] - ps["x1_m"]) * ux_s + (pm["y1_m"] - ps["y1_m"]) * uy_s
                    s_proj_2 = (pm["x2_m"] - ps["x1_m"]) * ux_s + (pm["y2_m"] - ps["y1_m"]) * uy_s

                    joints_m = orig_joint_by_idx.get(move_idx, [])
                    lane_mult_order: tuple[float, ...] = (1.0, -1.0, 2.0, -2.0, 3.0, -3.0)
                    if joints_m:
                        net_side = 0.0
                        for _sep_m, nb_i_m, nb_ep_m, _jk_m, _og_m in joints_m:
                            nb_r_m = lane_recs[nb_i_m]
                            if nb_r_m["is_vertical"]:
                                continue
                            fx_nb = nb_r_m["x2_m"] if nb_ep_m == 1 else nb_r_m["x1_m"]
                            fy_nb = nb_r_m["y2_m"] if nb_ep_m == 1 else nb_r_m["y1_m"]
                            net_side += (fx_nb - ps["x1_m"]) * nx_s + (fy_nb - ps["y1_m"]) * ny_s
                        if net_side < -1e-6:
                            lane_mult_order = (-1.0, 1.0, -2.0, 2.0, -3.0, 3.0)

                    chosen_xy: tuple[float, float, float, float] | None = None
                    chosen_nb_updates: list[tuple[int, int, float, float]] = []
                    chosen_conn_pipes: list[dict[str, Any]] = []
                    chosen_clear_fixed_eps: list[int] = []

                    for lane_mult in lane_mult_order:
                        sh_x = nx_s * req_off * lane_mult
                        sh_y = ny_s * req_off * lane_mult
                        if is_collin:
                            cx1, cy1 = pm["x1_m"] + sh_x, pm["y1_m"] + sh_y
                            cx2, cy2 = pm["x2_m"] + sh_x, pm["y2_m"] + sh_y
                        else:
                            cx1 = ps["x1_m"] + s_proj_1 * ux_s + sh_x
                            cy1 = ps["y1_m"] + s_proj_1 * uy_s + sh_y
                            cx2 = ps["x1_m"] + s_proj_2 * ux_s + sh_x
                            cy2 = ps["y1_m"] + s_proj_2 * uy_s + sh_y
                        if _seg_hits_tank(cx1, cy1, cx2, cy2, pm["outer_d_m"]):
                            continue
                        skip_m = {move_idx, *(nb_i_m for _, nb_i_m, _, _, _ in joints_m)}
                        if _seg_hits_obstacle_pipe(cx1, cy1, cx2, cy2, pm["outer_d_m"], skip_m):
                            continue

                        if not joints_m:
                            chosen_xy = (cx1, cy1, cx2, cy2)
                            break

                        # Verify & synthesize topological joint preservation (`R13-P0-6`) at both endpoints of `move_idx`
                        cand_nb_updates: list[tuple[int, int, float, float]] = []
                        cand_conn_pipes: list[dict[str, Any]] = []
                        cand_clear_fixed: list[int] = []
                        all_eps_ok = True
                        lc_m = max(1e-6, math.hypot(cx2 - cx1, cy2 - cy1))

                        for self_ep_k in (1, 2):
                            ep_js = [jm for jm in joints_m if jm[0] == self_ep_k]
                            if not ep_js:
                                continue
                            ox_k = pm["x1_m"] if self_ep_k == 1 else pm["x2_m"]
                            oy_k = pm["y1_m"] if self_ep_k == 1 else pm["y2_m"]
                            tx_k = cx1 if self_ep_k == 1 else cx2
                            ty_k = cy1 if self_ep_k == 1 else cy2
                            shift_d = math.hypot(tx_k - ox_k, ty_k - oy_k)
                            if shift_d <= 0.004:
                                continue

                            peer_set_k = {jm[1] for jm in ep_js}
                            # Strategy A: synchronously adjust connected branch endpoint(s) to `(tx_k, ty_k)` when unpinned & clash-free
                            can_sync_all = True
                            ep_sync_updates: list[tuple[int, int, float, float]] = []
                            u_mx = ((cx2 - cx1) / lc_m) if self_ep_k == 1 else ((cx1 - cx2) / lc_m)
                            u_my = ((cy2 - cy1) / lc_m) if self_ep_k == 1 else ((cy1 - cy2) / lc_m)

                            for _se, nb_idx, nb_ep, _jk, _og in ep_js:
                                nb_r = lane_recs[nb_idx]
                                nb_raw = lane_pipes[nb_idx]
                                if (
                                    nb_r["is_vertical"]
                                    or nb_idx in anchor_indices
                                    or nb_idx in shifted_indices
                                    or bool(nb_raw.get("pin_xy"))
                                    or bool(nb_raw.get("fixed_xy"))
                                    or bool(nb_raw.get(f"fixed_xy{nb_ep}"))
                                    or nb_raw.get(f"fixed_x{nb_ep}_m") is not None
                                    or nb_raw.get(f"fixed_y{nb_ep}_m") is not None
                                ):
                                    can_sync_all = False
                                    break
                                other_js_nb = [
                                    j_nb for j_nb in orig_joint_by_idx.get(nb_idx, ())
                                    if j_nb[0] == nb_ep and j_nb[1] != move_idx and j_nb[1] not in peer_set_k
                                ]
                                if other_js_nb:
                                    can_sync_all = False
                                    break
                                nb_ox = nb_r["x1_m"] if nb_ep == 1 else nb_r["x2_m"]
                                nb_oy = nb_r["y1_m"] if nb_ep == 1 else nb_r["y2_m"]
                                if _point_near_tank_wall(nb_ox, nb_oy):
                                    can_sync_all = False
                                    break
                                nx1_nb = tx_k if nb_ep == 1 else nb_r["x1_m"]
                                ny1_nb = ty_k if nb_ep == 1 else nb_r["y1_m"]
                                nx2_nb = nb_r["x2_m"] if nb_ep == 1 else tx_k
                                ny2_nb = nb_r["y2_m"] if nb_ep == 1 else ty_k
                                nlen_nb = math.hypot(nx2_nb - nx1_nb, ny2_nb - ny1_nb)
                                if nlen_nb < max(1.20, 2.2 * nb_r["outer_d_m"]):
                                    can_sync_all = False
                                    break
                                fx_nb = nx2_nb if nb_ep == 1 else nx1_nb
                                fy_nb = ny2_nb if nb_ep == 1 else ny1_nb
                                u_nbx = (fx_nb - tx_k) / nlen_nb
                                u_nby = (fy_nb - ty_k) / nlen_nb
                                if (u_mx * u_nbx + u_my * u_nby) > 0.70:
                                    can_sync_all = False
                                    break
                                if _seg_hits_tank(nx1_nb, ny1_nb, nx2_nb, ny2_nb, nb_r["outer_d_m"]):
                                    can_sync_all = False
                                    break
                                if _seg_hits_obstacle_pipe(
                                    nx1_nb, ny1_nb, nx2_nb, ny2_nb, nb_r["outer_d_m"], {move_idx, nb_idx, *peer_set_k}
                                ):
                                    can_sync_all = False
                                    break
                                ep_sync_updates.append((nb_idx, nb_ep, tx_k, ty_k))

                            if can_sync_all:
                                cand_nb_updates.extend(ep_sync_updates)
                                continue

                            # Strategy B: synthesize a clash-free dogleg transition segment `{id}-CONN{self_ep_k}`
                            min_dogleg_len = max(1.80, 2.2 * pm["outer_d_m"] + min_h_clear)
                            if shift_d < min_dogleg_len:
                                all_eps_ok = False
                                break
                            if _seg_hits_tank(ox_k, oy_k, tx_k, ty_k, pm["outer_d_m"]):
                                all_eps_ok = False
                                break
                            if _seg_hits_obstacle_pipe(ox_k, oy_k, tx_k, ty_k, pm["outer_d_m"], {move_idx, *peer_set_k}):
                                all_eps_ok = False
                                break
                            u_dlx = (tx_k - ox_k) / shift_d
                            u_dly = (ty_k - oy_k) / shift_d
                            # Reject doglegs folding acutely back onto `nb` or non-adjacent shallow clashes
                            non_adj_clash = False
                            for _se, nb_idx, nb_ep_b, _jk, _og in ep_js:
                                nb_r = lane_recs[nb_idx]
                                if nb_r["is_vertical"]:
                                    if _segment_circle_clip_2d(
                                        cx1, cy1, cx2, cy2,
                                        nb_r["x1_m"], nb_r["y1_m"],
                                        0.5 * (pm["outer_d_m"] + nb_r["outer_d_m"]) + min_h_clear - 1e-6,
                                    ) is not None:
                                        non_adj_clash = True
                                        break
                                elif nb_r["length_m"] > 1e-6:
                                    fx_b = nb_r["x2_m"] if nb_ep_b == 1 else nb_r["x1_m"]
                                    fy_b = nb_r["y2_m"] if nb_ep_b == 1 else nb_r["y1_m"]
                                    u_nbb_x = (fx_b - ox_k) / nb_r["length_m"]
                                    u_nbb_y = (fy_b - oy_k) / nb_r["length_m"]
                                    # Vectors leaving `(ox_k, oy_k)` along dogleg vs along `nb` must not fold back (`< 45 deg`)
                                    if (u_dlx * u_nbb_x + u_dly * u_nbb_y) > 0.70:
                                        non_adj_clash = True
                                        break
                                    sin_nb_m = abs(
                                        (cx2 - cx1) * (nb_r["y2_m"] - nb_r["y1_m"])
                                        - (cy2 - cy1) * (nb_r["x2_m"] - nb_r["x1_m"])
                                    ) / (lc_m * nb_r["length_m"])
                                    if sin_nb_m <= SHALLOW_SIN_MAX:
                                        _, _, d_nb_m = _closest_points_segments_nd(
                                            (cx1, cy1), (cx2, cy2),
                                            (nb_r["x1_m"], nb_r["y1_m"]), (nb_r["x2_m"], nb_r["y2_m"]),
                                        )
                                        if d_nb_m < 0.5 * (pm["outer_d_m"] + nb_r["outer_d_m"]) + min_h_clear - 1e-6:
                                            non_adj_clash = True
                                            break
                            if non_adj_clash:
                                all_eps_ok = False
                                break

                            conn_id = f"{pm['id']}-CONN{self_ep_k}"
                            z_ref_k = pm["z1_init"] if self_ep_k == 1 else pm["z2_init"]
                            gz_ref_k = pm["gz1_m"] if self_ep_k == 1 else pm["gz2_m"]
                            raw_pm = lane_pipes[move_idx]
                            fz_key = f"fixed_z{self_ep_k}_m"
                            fz_val = raw_pm.get(fz_key)
                            if self_ep_k == 1:
                                conn_dict: dict[str, Any] = {
                                    "id": conn_id,
                                    "pipe_id": conn_id,
                                    "system": pm["system"],
                                    "medium": raw_pm.get("medium", pm["system"]),
                                    "dn_mm": pm["dn_mm"],
                                    "pressure_pipe": pm["pressure_pipe"],
                                    "steel_casing": pm["steel_casing"],
                                    "is_transition_segment": True,
                                    "x1_m": ox_k,
                                    "y1_m": oy_k,
                                    "z1_invert_m": z_ref_k,
                                    "x2_m": tx_k,
                                    "y2_m": ty_k,
                                    "z2_invert_m": z_ref_k,
                                    "ground_z1_m": gz_ref_k,
                                    "ground_z2_m": gz_ref_k,
                                }
                                if fz_val is not None:
                                    conn_dict["fixed_z1_m"] = float(fz_val)
                                    cand_clear_fixed.append(1)
                            else:
                                conn_dict = {
                                    "id": conn_id,
                                    "pipe_id": conn_id,
                                    "system": pm["system"],
                                    "medium": raw_pm.get("medium", pm["system"]),
                                    "dn_mm": pm["dn_mm"],
                                    "pressure_pipe": pm["pressure_pipe"],
                                    "steel_casing": pm["steel_casing"],
                                    "is_transition_segment": True,
                                    "x1_m": tx_k,
                                    "y1_m": ty_k,
                                    "z1_invert_m": z_ref_k,
                                    "x2_m": ox_k,
                                    "y2_m": oy_k,
                                    "z2_invert_m": z_ref_k,
                                    "ground_z1_m": gz_ref_k,
                                    "ground_z2_m": gz_ref_k,
                                }
                                if fz_val is not None:
                                    conn_dict["fixed_z2_m"] = float(fz_val)
                                    cand_clear_fixed.append(2)
                            cand_conn_pipes.append(conn_dict)

                        if all_eps_ok:
                            chosen_xy = (cx1, cy1, cx2, cy2)
                            chosen_nb_updates = cand_nb_updates
                            chosen_conn_pipes = cand_conn_pipes
                            chosen_clear_fixed_eps = cand_clear_fixed
                            break

                    if chosen_xy is not None:
                        mono_z_pairs.append((stay_idx, move_idx))
                        anchor_indices.add(stay_idx)
                        lane_pipes[move_idx]["x1_m"], lane_pipes[move_idx]["y1_m"], lane_pipes[move_idx]["x2_m"], lane_pipes[move_idx]["y2_m"] = chosen_xy
                        for ep_clr in chosen_clear_fixed_eps:
                            lane_pipes[move_idx].pop(f"fixed_z{ep_clr}_m", None)
                        for nb_u_idx, nb_u_ep, nb_ux, nb_uy in chosen_nb_updates:
                            lane_pipes[nb_u_idx][f"x{nb_u_ep}_m"] = nb_ux
                            lane_pipes[nb_u_idx][f"y{nb_u_ep}_m"] = nb_uy
                        if chosen_conn_pipes:
                            lane_pipes.extend(chosen_conn_pipes)
                        lane_recs = _build_pipe_records(lane_pipes)
                        shifted_indices.add(move_idx)
                        break

            # Enforce monotonic non-crossing Z order first; if shallow-skew endpoints are oppositely pinned in Z,
            # allow independent Z profiles once separated into full-clearance parallel trench lanes!
            best_lane_sol: tuple[dict[str, Any], dict[str, Any]] | None = None
            fallback_lane_sol: tuple[dict[str, Any], dict[str, Any]] | None = None
            trial_modes: tuple[int, ...] = (0, 1, 2) if has_shallow_skew else (0, 1)
            for flip_dir in trial_modes:
                mono_rows: list[tuple[dict[int, float], float, str]] = []
                if flip_dir in (0, 1):
                    for s_idx, m_idx in mono_z_pairs:
                        hi_i, lo_i = (s_idx, m_idx) if flip_dir == 0 else (m_idx, s_idx)
                        ps_r, pm_r = lane_recs[hi_i], lane_recs[lo_i]
                        dot_dir = (ps_r["x2_m"] - ps_r["x1_m"]) * (pm_r["x2_m"] - pm_r["x1_m"]) + (ps_r["y2_m"] - ps_r["y1_m"]) * (pm_r["y2_m"] - pm_r["y1_m"])
                        if dot_dir >= 0.0:
                            mono_rows.append(({2 * lo_i: 1.0, 2 * hi_i: -1.0}, 0.0, "corridor_z_order"))
                            mono_rows.append(({2 * lo_i + 1: 1.0, 2 * hi_i + 1: -1.0}, 0.0, "corridor_z_order"))
                        else:
                            mono_rows.append(({2 * lo_i + 1: 1.0, 2 * hi_i: -1.0}, 0.0, "corridor_z_order"))
                            mono_rows.append(({2 * lo_i: 1.0, 2 * hi_i + 1: -1.0}, 0.0, "corridor_z_order"))
                cand_bnb = _solve_bnb_for_records(lane_recs, extra_z_rows=mono_rows)
                if cand_bnb["feasible"] and cand_bnb["best_z"] is not None:
                    cand_opt_p = _materialize_pipes(lane_recs, cand_bnb["best_z"])
                    cand_aud = audit_wwtp_yard_piping_3d(
                        cand_opt_p,
                        tanks=tanks_raw,
                        min_vertical_clearance_m=min_v_clear,
                        min_horizontal_clearance_m=min_h_clear,
                        min_gravity_slope_permille=min_slope_floor,
                        ground_elevation_m=ground_m,
                        min_cover_depth_m=cover_min,
                        original_pipes=raw_pipes,
                        expected_joints=orig_shared_joints,
                    )
                    if (
                        cand_aud["clash_count"] == 0
                        and cand_aud.get("disconnected_joint_count", 0) == 0
                        and not cand_aud.get("issues")
                    ):
                        best_lane_sol = (cand_bnb, cand_aud)
                        break
                    if (
                        cand_aud["clash_count"] == 0
                        and cand_aud.get("disconnected_joint_count", 0) == 0
                        and fallback_lane_sol is None
                    ):
                        fallback_lane_sol = (cand_bnb, cand_aud)
            if best_lane_sol is None:
                best_lane_sol = fallback_lane_sol
            if best_lane_sol is not None:
                p_records = lane_recs
                bnb_res, post_audit = best_lane_sol

    if not bnb_res["feasible"] or bnb_res["best_z"] is None:
        return {
            "schema_version": "cad-wwtp-lp-inverts/v1",
            "status": "infeasible",
            "passed": False,
            "solver_backend": bnb_res["solver_backend"],
            "pivot_count": bnb_res["pivot_count"],
            "message_zh": "管底标高线性规划无可行解：请检查最大覆土深度 max_cover_depth_m 或固定标高边界条件。",
        }

    z_opt = bnb_res["best_z"]
    optimized_pipes = _materialize_pipes(p_records, z_opt)
    profile_rows: list[dict[str, Any]] = []
    init_excav_proxy = 0.0
    lp_excav_proxy = 0.0
    total_trench_vol_m3 = 0.0

    for e, pr in enumerate(p_records):
        z1_v = round(z_opt[2 * e], 4)
        z2_v = round(z_opt[2 * e + 1], 4)
        hl = pr["length_m"]
        gz_mid = 0.5 * (pr["gz1_m"] + pr["gz2_m"])
        if not pr["is_vertical"]:
            init_excav_proxy += hl * max(0.0, gz_mid - 0.5 * (pr["z1_init"] + pr["z2_init"]))
            avg_depth_inv = max(0.0, gz_mid - 0.5 * (z1_v + z2_v))
            lp_excav_proxy += hl * avg_depth_inv
            trench_w = pr["outer_d_m"] + 0.70
            total_trench_vol_m3 += hl * trench_w * (avg_depth_inv + pr["wall_t_m"] + 0.10)
        slope_pm = 0.0 if pr["is_vertical"] else round(((z1_v - z2_v) / hl) * 1000.0, 2)
        cov_start = round(pr["gz1_m"] - (z1_v + pr["d_crown_m"]), 3)
        cov_end = round(pr["gz2_m"] - (z2_v + pr["d_crown_m"]), 3)

        profile_rows.append(
            {
                "pipe_id": pr["id"],
                "system": pr["system"],
                "dn_mm": int(round(pr["dn_mm"])),
                "length_m": round(hl, 2),
                "z1_invert_m": z1_v,
                "z2_invert_m": z2_v,
                "slope_permille": slope_pm,
                "min_required_slope_permille": round(pr["req_slope_permille"], 2),
                "cover_start_m": cov_start,
                "cover_end_m": cov_end,
            }
        )

    if post_audit is None:
        post_audit = audit_wwtp_yard_piping_3d(
            optimized_pipes,
            tanks=tanks_raw,
            min_vertical_clearance_m=min_v_clear,
            min_horizontal_clearance_m=min_h_clear,
            min_gravity_slope_permille=min_slope_floor,
            ground_elevation_m=ground_m,
            min_cover_depth_m=cover_min,
            original_pipes=raw_pipes,
            expected_joints=orig_shared_joints,
        )

    has_disconnected_joint = post_audit.get("disconnected_joint_count", 0) > 0
    if has_disconnected_joint:
        final_status = "failed"
        final_passed = False
    elif post_audit["clash_count"] == 0:
        final_status = "passed"
        final_passed = True
    else:
        final_status = "partial"
        final_passed = False

    return {
        "schema_version": "cad-wwtp-lp-inverts/v1",
        "status": final_status,
        "passed": final_passed,
        "solver_backend": bnb_res["solver_backend"],
        "pivot_count": bnb_res["pivot_count"],
        "ground_elevation_m": ground_m,
        "elevation_datum": elevation_datum or ("相对标高" if abs(ground_m) < 1e-6 else "绝对高程"),
        "min_cover_depth_m": cover_min,
        "max_cover_depth_m": cover_max,
        "min_manhole_drop_m": drop_min,
        "initial_excavation_proxy_m2": round(init_excav_proxy, 4),
        "objective_excavation_proxy_m2": round(lp_excav_proxy, 4),
        "total_trench_volume_m3": round(total_trench_vol_m3, 3),
        "constraint_counts": bnb_res["constraint_counts"],
        "invert_profile_table": profile_rows,
        "optimized_pipes": optimized_pipes,
        "clash_audit": post_audit,
    }


def _synthesize_chicago_idf_storm_inflow(spec: Mapping[str, Any]) -> tuple[list[float], list[float], dict[str, Any]]:
    """Synthesize exact volume-conserving Keifer-Chu Chicago storm runoff hydrograph (`Q_in [m3/s]`)."""
    dur_min = float(spec.get("storm_duration_min", spec.get("duration_min", 120.0)))
    dt_min = float(spec.get("time_step_min", spec.get("dt_min", 5.0)))
    if not (math.isfinite(dur_min) and dur_min > 0.0):
        raise ValueError(f"storm_duration_min must be finite and positive, got {dur_min!r}")
    if not (math.isfinite(dt_min) and dt_min > 0.0):
        raise ValueError(f"dt_min / time_step_min must be finite and positive, got {dt_min!r}")
    step_dts = _build_storm_step_durations(dur_min, dt_min)
    total_t = sum(step_dts)

    raw_inflow = None
    for inf_key in ("inflow_m3_s", "inflow_hydrograph", "inflow_series_m3_s"):
        if inf_key in spec and spec[inf_key] is not None:
            raw_inflow = spec[inf_key]
            break
    if raw_inflow is not None:
        if isinstance(raw_inflow, (str, bytes)) or not isinstance(raw_inflow, Sequence) or len(raw_inflow) == 0:
            raise ValueError("inflow_m3_s / inflow_hydrograph must be a non-empty numeric sequence")
        q_list: list[float] = []
        for k_idx, v in enumerate(raw_inflow):
            if isinstance(v, bool):
                raise ValueError(f"inflow[{k_idx}] must be numeric, got {v!r}")
            qv = float(v)
            if not math.isfinite(qv) or qv < 0.0:
                raise ValueError(f"inflow[{k_idx}] must be finite and non-negative (>= 0 m3/s), got {v!r}")
            q_list.append(qv)
        dts = [dt_min] * len(q_list)
        return q_list, dts, {"mode": "explicit_hydrograph", "duration_min": sum(dts), "peak_inflow_m3_s": round(max(q_list), 4)}

    p_yr = float(spec.get("return_period_yr", spec.get("design_return_period_yr", 5.0)))
    a1_mm = float(spec.get("idf_A1", 18.5))
    c_idf = float(spec.get("idf_C", 0.85))
    b_idf = float(spec.get("idf_b", 10.0))
    n_idf = float(spec.get("idf_n", 0.72))
    raw_r_peak = float(spec.get("chicago_peak_ratio", 0.40))
    raw_psi = float(spec.get("runoff_coeff", 0.65))
    raw_area = float(spec.get("catchment_area_ha", 14.0))
    raw_q_base = float(spec.get("baseflow_m3_s", 0.06))
    for fn, fv, min_v in (
        ("return_period_yr", p_yr, 0.1),
        ("idf_A1", a1_mm, 0.1),
        ("idf_C", c_idf, 0.0),
        ("idf_b", b_idf, 0.0),
        ("idf_n", n_idf, 0.05),
        ("chicago_peak_ratio", raw_r_peak, 0.01),
        ("runoff_coeff", raw_psi, 0.01),
        ("catchment_area_ha", raw_area, 0.01),
        ("baseflow_m3_s", raw_q_base, 0.0),
    ):
        if not math.isfinite(fv) or fv < min_v:
            raise ValueError(f"{fn} must be finite and >= {min_v}, got {fv!r}")

    r_peak = min(0.85, max(0.15, raw_r_peak))
    psi = min(1.0, max(0.05, raw_psi))
    area_ha = max(0.1, raw_area)
    q_base = raw_q_base

    # A_num in mm * min^(n-1) so cumulative depth over duration u [min] is H(u) = A_num * u / (u + b)^n [mm]
    a_num = a1_mm * (1.0 + c_idf * math.log10(max(0.5, p_yr)))
    t_pk = r_peak * total_t

    def _cum_rain_mm(tau_min: float) -> float:
        """Exact analytical antiderivative of Chicago intensity `int_0^tau i(s) ds` [mm]."""
        tc = max(0.0, min(total_t, tau_min))
        if tc <= t_pk:
            u0 = t_pk / r_peak
            u1 = (t_pk - tc) / r_peak
            h0 = a_num * u0 / ((u0 + b_idf) ** n_idf)
            h1 = (a_num * u1 / ((u1 + b_idf) ** n_idf)) if u1 > 1e-12 else 0.0
            return r_peak * (h0 - h1)
        u0_pre = t_pk / r_peak
        h_pre = r_peak * (a_num * u0_pre / ((u0_pre + b_idf) ** n_idf))
        u_post = (tc - t_pk) / (1.0 - r_peak)
        h_post = (1.0 - r_peak) * (a_num * u_post / ((u_post + b_idf) ** n_idf))
        return h_pre + h_post

    q_series: list[float] = []
    acc_t = 0.0
    for d_k in step_dts:
        rain_step_mm = max(0.0, _cum_rain_mm(acc_t + d_k) - _cum_rain_mm(acc_t))
        acc_t += d_k
        # 1 mm over 1 ha = 10 m^3
        runoff_vol_m3 = psi * area_ha * 10.0 * rain_step_mm
        q_runoff = runoff_vol_m3 / (d_k * 60.0)
        q_series.append(q_base + q_runoff)

    total_rain_mm = _cum_rain_mm(total_t)
    return q_series, step_dts, {
        "mode": "chicago_idf_hyetograph",
        "return_period_yr": p_yr,
        "chicago_peak_ratio": r_peak,
        "catchment_area_ha": area_ha,
        "runoff_coeff": psi,
        "total_rainfall_mm": round(total_rain_mm, 3),
        "peak_inflow_m3_s": round(max(q_series), 4),
    }


def optimize_storm_detention_and_outfall(spec: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Multi-Objective IDF/Chicago Storm Detention Basin, Hysteresis Pump & Tidal Flap-Gate Optimizer.

    Searches `(detention_volume_m3, weir_crest_m, pump_start_m, pump_stop_m, flap_gate_dn_mm)` under
    Chicago/IDF storm inflow and external tidal stage curve using vectorized 2D NumPy batch time-stepping,
    enforcing:
      - Zero surface flooding (`total_overflow_volume_m3 == 0.0` & `min_freeboard_m >= min_required_freeboard_m`)
      - Strict mass-balance closure (`|mass_balance_error_m3| < 1e-4`)
      - Zero reverse tidal backflow via flap-gate check protection (`backflow_volume_m3 == 0.0`)
    and returning the Pareto-optimal frontier + minimum lifecycle CAPEX + pumping energy design
    (or a clean structured `"infeasible"` report when boundary conditions admit no feasible solution).
    Accepts `tide_levels_m` and `freeboard_min_m` when `receiving_stage_m` and
    `min_required_freeboard_m`, respectively, are omitted.
    """
    if spec is not None and not isinstance(spec, Mapping):
        raise ValueError(f"spec must be a mapping or None, got {type(spec).__name__}")
    cfg = dict(spec or {})
    ground_m, flood_m, elevation_datum, _, _ = _resolve_wwtp_datum_and_defaults(cfg)

    q_in_series, step_dts_min, storm_meta = _synthesize_chicago_idf_storm_inflow(cfg)
    total_dur_min = sum(step_dts_min)

    # External tidal stage curve H_tide(t) [m]
    raw_tide = cfg.get("receiving_stage_m", cfg.get("tide_levels_m"))
    tide_pts: list[float] | None = None
    if raw_tide is not None:
        if isinstance(raw_tide, (str, bytes)) or not isinstance(raw_tide, Sequence) or len(raw_tide) == 0:
            raise ValueError("receiving_stage_m must be a non-empty numeric sequence")
        tide_pts = []
        for idx_t, tv in enumerate(raw_tide):
            tf = float(tv)
            if not math.isfinite(tf):
                raise ValueError(f"receiving_stage_m[{idx_t}] must be finite, got {tv!r}")
            tide_pts.append(tf)
        tide_high = max(tide_pts)
        tide_low = min(tide_pts)
        tide_period_min = 120.0
        tide_peak_min = 0.0

        def _tide_at(t_min: float) -> float:
            assert tide_pts is not None
            if len(tide_pts) == 1 or total_dur_min <= 1e-9:
                return tide_pts[0]
            u = max(0.0, min(1.0, t_min / total_dur_min)) * float(len(tide_pts) - 1)
            k0 = min(len(tide_pts) - 1, int(math.floor(u)))
            k1 = min(len(tide_pts) - 1, k0 + 1)
            return tide_pts[k0] + (u - k0) * (tide_pts[k1] - tide_pts[k0])

    else:
        tide_high = float(cfg.get("tide_high_m", cfg.get("receiving_high_tide_m", flood_m + 0.65)))
        tide_low = float(cfg.get("tide_low_m", cfg.get("normal_tailwater_m", ground_m - 1.10)))
        tide_period_min = max(30.0, float(cfg.get("tide_period_min", max(120.0, total_dur_min * 1.2))))
        tide_peak_min = float(cfg.get("tide_peak_time_min", 0.55 * total_dur_min))
        if not all(math.isfinite(v) for v in (tide_high, tide_low, tide_period_min, tide_peak_min)):
            raise ValueError("tidal stage parameters must be finite")
        t_mean = 0.5 * (tide_high + tide_low)
        t_amp = 0.5 * (tide_high - tide_low)

        def _tide_at(t_min: float) -> float:
            return t_mean + t_amp * math.cos(2.0 * math.pi * (t_min - tide_peak_min) / tide_period_min)

    top_wall_m = float(cfg.get("top_wall_m", ground_m))
    bottom_m = float(cfg.get("bottom_level_m", top_wall_m - 4.20))
    req_freeboard = float(cfg.get("min_required_freeboard_m", cfg.get("freeboard_min_m", 0.30)))
    h_init = float(cfg.get("initial_level_m", bottom_m + 0.25))
    b_weir = float(cfg.get("weir_width_m", 4.0))
    if not all(math.isfinite(v) for v in (top_wall_m, bottom_m, req_freeboard, h_init, b_weir)) or req_freeboard < 0.0 or b_weir <= 0.0:
        raise ValueError("basin geometry parameters must be finite with min_required_freeboard_m >= 0 and weir_width_m > 0")
    if h_init < bottom_m - 1e-6:
        raise ValueError(f"initial_level_m ({h_init}) cannot be below bottom_level_m ({bottom_m})")

    eff_depth_m = top_wall_m - req_freeboard - bottom_m
    if eff_depth_m <= 0.60:
        raise ValueError(
            f"effective detention depth ({eff_depth_m:.2f} m) between bottom_level_m ({bottom_m}) and "
            f"top_wall_m - freeboard ({top_wall_m - req_freeboard}) must exceed 0.60 m"
        )

    eta_pump = min(0.92, max(0.45, float(cfg.get("pump_efficiency", 0.76))))
    unit_tank_cny_m3 = float(cfg.get("tank_unit_cost_cny_per_m3", 1650.0))
    electricity_cny_kwh = float(cfg.get("electricity_price_cny_per_kwh", 0.85))
    design_storms_lifecycle = float(cfg.get("lifecycle_equivalent_storms", 180.0))

    total_storm_vol_m3 = sum(qk * (dk * 60.0) for qk, dk in zip(q_in_series, step_dts_min))
    peak_q_in = max(q_in_series)
    max_safe_level = top_wall_m - req_freeboard

    def _subdivisions(max_sub_dt_s: float) -> tuple[int, ...]:
        eff_dt_cap = max(max_sub_dt_s, (total_dur_min * 60.0) / 864.0)
        min_n_sub = 3 if eff_dt_cap > 15.0 else 4
        return tuple(
            max(min_n_sub if step_s > eff_dt_cap else 1, math.ceil(step_s / eff_dt_cap))
            for step_s in (dt * 60.0 for dt in step_dts_min)
        )

    def _build_substep_forcing(subdivisions: tuple[int, ...]) -> tuple[list[float], list[float], list[float]]:
        q_sub: list[float] = []
        dt_sub: list[float] = []
        tide_sub: list[float] = []
        elapsed_m = 0.0
        for s_i, n_sub in enumerate(subdivisions):
            qi = q_in_series[s_i]
            step_s = step_dts_min[s_i] * 60.0
            ds = step_s / float(n_sub)
            for sub_j in range(n_sub):
                t_mid = elapsed_m + ((sub_j + 0.5) * ds) / 60.0
                q_sub.append(qi)
                dt_sub.append(ds)
                tide_sub.append(_tide_at(t_mid))
            elapsed_m += step_dts_min[s_i]
        return q_sub, dt_sub, tide_sub

    def _flap_cost(dn_mm: int) -> float:
        return 12000.0 + 38.0 * float(dn_mm) + 0.022 * float(dn_mm * dn_mm)

    def _capex(vol_m3: float, dn_mm: int, q_pump_cap: float, peak_pump_kw: float) -> float:
        rated = max(15.0, peak_pump_kw if peak_pump_kw > 0.0 else (9.81 * q_pump_cap * 5.0 / eta_pump))
        return unit_tank_cny_m3 * vol_m3 + _flap_cost(dn_mm) + (35000.0 + 1450.0 * rated)

    def _format_candidate_record(
        vol_m3: float,
        w_crest: float,
        p_start: float,
        p_stop: float,
        dn_mm: int,
        q_pump_cap: float,
        *,
        h_end: float,
        h_peak: float,
        vol_in: float,
        vol_grav: float,
        vol_back: float,
        vol_pump: float,
        vol_ovf: float,
        energy_kwh: float,
        peak_pump_kw: float,
        with_flap_gate: bool = True,
    ) -> dict[str, Any]:
        area_det = max(10.0, vol_m3 / eff_depth_m)
        delta_storage = area_det * (h_end - h_init)
        mass_err = abs((vol_in + vol_back) - (delta_storage + vol_grav + vol_pump + vol_ovf))
        min_fb = top_wall_m - h_peak
        capex_cny = _capex(vol_m3, dn_mm, q_pump_cap, peak_pump_kw)
        lifecycle_cny = capex_cny + design_storms_lifecycle * electricity_cny_kwh * energy_kwh
        feasible = bool(
            vol_ovf <= 1e-9
            and min_fb >= req_freeboard - 1e-6
            and (not with_flap_gate or vol_back <= 1e-9)
            and mass_err < 1.0e-4
        )
        return {
            "feasible": feasible,
            "detention_volume_m3": round(vol_m3, 2),
            "basin_area_m2": round(area_det, 2),
            "weir_crest_m": round(w_crest, 3),
            "pump_start_m": round(p_start, 3),
            "pump_stop_m": round(p_stop, 3),
            "flap_gate_dn_mm": int(dn_mm),
            "pump_capacity_m3_s": round(q_pump_cap, 4),
            "capex_cny": round(capex_cny, 2),
            "pumping_energy_kwh": round(energy_kwh, 4),
            "lifecycle_cost_cny": round(lifecycle_cny, 2),
            "peak_water_level_m": round(h_peak, 4),
            "min_freeboard_m": round(min_fb, 4),
            "total_inflow_volume_m3": round(vol_in, 4),
            "gravity_outfall_volume_m3": round(vol_grav, 4),
            "pumped_volume_m3": round(vol_pump, 4),
            "total_overflow_volume_m3": round(vol_ovf, 6),
            "backflow_volume_m3": round(vol_back, 6),
            "mass_balance_error_m3": round(mass_err, 10),
        }

    def _simulate_metrics(
        cand_specs: Sequence[tuple[float, float, float, float, int, float]],
        *,
        forcing: tuple[list[float], list[float], list[float]],
        with_flap_gate: bool = True,
    ) -> list[dict[str, float]]:
        if not cand_specs:
            return []
        q_sub, dt_sub, tide_sub = forcing
        n_sub_tot = len(q_sub)

        try:
            import numpy as np  # type: ignore
        except Exception:
            np = None  # type: ignore[assignment]

        # The unprotected outfall is evaluated separately for the selected design.
        # Keep its reverse-flow terms in the scalar solver.
        if np is not None and with_flap_gate and len(cand_specs) >= 2:
            mc = len(cand_specs)
            vols = np.array([c[0] for c in cand_specs], dtype=np.float64)
            w_crest = np.array([c[1] for c in cand_specs], dtype=np.float64)
            p_start = np.array([c[2] for c in cand_specs], dtype=np.float64)
            p_stop = np.array([c[3] for c in cand_specs], dtype=np.float64)
            dns_m = np.array([float(c[4]) / 1000.0 for c in cand_specs], dtype=np.float64)
            q_pump_cap = np.array([c[5] for c in cand_specs], dtype=np.float64)

            area_det = np.maximum(10.0, vols / eff_depth_m)
            inv_area = 1.0 / area_det
            c_culv = 0.66 * (0.25 * math.pi * dns_m * dns_m) * math.sqrt(2.0 * 9.80665)
            pipe_threshold = (bottom_m + np.maximum(0.5 * dns_m, 0.35)) + 0.015
            c_ovf = 1.55 * np.maximum(4.0 * b_weir, 2.0 * np.sqrt(area_det))
            c_weir = 1.84 * b_weir
            min_wc = float(np.min(w_crest))
            # Conservative bounds at the longest time step. A running pump is
            # always above its stop level. Any nonzero outlet flow requires a
            # level above the lower of the crest and stop levels. Below the wall,
            # even an unrestricted weir cannot exceed the culvert's capacity.
            # Otherwise retain the full per-candidate storage/overflow limiters.
            min_rate = area_det / max(dt_sub)
            full_pump = ((p_stop - (bottom_m + 0.12)) * min_rate > q_pump_cap * (1.0 + 1e-12)).all()
            max_gravity = c_culv * np.sqrt(np.maximum(0.0, top_wall_m - pipe_threshold))
            min_available = (np.minimum(p_stop, w_crest) - bottom_m) * min_rate
            full_storage = (min_available > (max_gravity + q_pump_cap) * (1.0 + 1e-12)).all()
            power_factor = 9.80665 / eta_pump
            pump_outlet = top_wall_m + 0.40

            h = np.full(mc, h_init, dtype=np.float64)
            h_peak = h.copy()
            pump_on = h >= p_start
            vol_in = 0.0
            vol_grav = np.zeros(mc, dtype=np.float64)
            vol_pump = np.zeros(mc, dtype=np.float64)
            vol_ovf = np.zeros(mc, dtype=np.float64)
            energy_kwh = np.zeros(mc, dtype=np.float64)
            peak_kw = np.zeros(mc, dtype=np.float64)

            dh_w = np.empty(mc, dtype=np.float64)
            q_grav = np.empty(mc, dtype=np.float64)
            q_c = np.empty(mc, dtype=np.float64)
            q_pump = np.empty(mc, dtype=np.float64)
            q_ovf = np.empty(mc, dtype=np.float64)
            tot_out = np.empty(mc, dtype=np.float64)
            max_out = np.empty(mc, dtype=np.float64)

            for k_step in range(n_sub_tot):
                qi = q_sub[k_step]
                ds = dt_sub[k_step]
                ht = tide_sub[k_step]
                vol_in += qi * ds

                pump_on |= h >= p_start
                pump_on &= h > p_stop
                highest = h.max()
                tide_threshold = ht + 0.015
                gravity_possible = highest > min_wc and highest > tide_threshold
                if not gravity_possible and highest <= top_wall_m and not pump_on.any():
                    # Every outlet is closed. Integrate this inflow sample and
                    # retain the peak, including a possible first wall crossing.
                    h += (qi * ds) * inv_area
                    np.maximum(h_peak, h, out=h_peak)
                    continue
                if gravity_possible:
                    np.subtract(h, w_crest, out=dh_w)
                    np.maximum(dh_w, 0.0, out=dh_w)
                    np.multiply(dh_w, np.sqrt(dh_w), out=q_grav)
                    q_grav *= c_weir
                    if ht > min_wc:
                        h2 = ht - w_crest
                        sub_m = (h2 > 0.0) & (h > tide_threshold)
                        if sub_m.any():
                            rat = np.minimum(0.999999, h2[sub_m] / dh_w[sub_m])
                            q_grav[sub_m] *= (1.0 - rat * np.sqrt(rat)) ** 0.385
                    # Zero culvert head also closes the flap at or below the receiving stage.
                    np.subtract(h, np.maximum(tide_threshold, pipe_threshold), out=q_c)
                    np.maximum(q_c, 0.0, out=q_c)
                    np.sqrt(q_c, out=q_c)
                    q_c *= c_culv
                    np.minimum(q_grav, q_c, out=q_grav)
                else:
                    q_grav.fill(0.0)

                if full_pump:
                    np.multiply(q_pump_cap, pump_on, out=q_pump)
                else:
                    np.subtract(h, bottom_m + 0.12, out=q_pump)
                    np.maximum(q_pump, 0.0, out=q_pump)
                    q_pump *= area_det / ds
                    np.minimum(q_pump, q_pump_cap, out=q_pump)
                    q_pump[~pump_on] = 0.0

                np.add(q_grav, q_pump, out=tot_out)
                spills = highest > top_wall_m
                if spills:
                    np.subtract(h, top_wall_m, out=q_ovf)
                    np.maximum(q_ovf, 0.0, out=q_ovf)
                    q_ovf *= c_ovf * np.sqrt(q_ovf)
                    tot_out += q_ovf
                if spills or not full_storage:
                    np.subtract(h, bottom_m, out=max_out)
                    max_out *= area_det / ds
                    max_out += qi
                    over = (tot_out > max_out) & (tot_out > 1e-12)
                    if over.any():
                        limited = np.maximum(0.0, max_out[over])
                        sc_q = limited / tot_out[over]
                        q_grav[over] *= sc_q
                        q_pump[over] *= sc_q
                        if spills:
                            q_ovf[over] *= sc_q
                        tot_out[over] = limited
                if spills:
                    vol_ovf += q_ovf * ds

                h_dyn = np.maximum(2.2, max(ht, pump_outlet) - h) + 1.15
                p_kw = power_factor * q_pump * h_dyn
                np.maximum(peak_kw, p_kw, out=peak_kw)
                energy_kwh += p_kw * (ds / 3600.0)

                h += ((qi - tot_out) * ds) * inv_area
                np.maximum(h_peak, h, out=h_peak)

                vol_grav += q_grav * ds
                vol_pump += q_pump * ds

            return [
                dict(
                    h_end=float(h[i]),
                    h_peak=float(h_peak[i]),
                    vol_in=vol_in,
                    vol_grav=float(vol_grav[i]),
                    vol_back=0.0,
                    vol_pump=float(vol_pump[i]),
                    vol_ovf=float(vol_ovf[i]),
                    energy_kwh=float(energy_kwh[i]),
                    peak_pump_kw=float(peak_kw[i]),
                )
                for i in range(mc)
            ]

        # Scalar fallback (also used for single-candidate `no_flap_baseline`)
        out_recs: list[dict[str, float]] = []
        for vol_m3, w_cr, p_st, p_sp, dn_mm, q_p_cap in cand_specs:
            area_det_s = max(10.0, vol_m3 / eff_depth_m)
            dn_m_s = float(dn_mm) / 1000.0
            area_pipe_s = 0.25 * math.pi * dn_m_s * dn_m_s
            z_pipe_s = bottom_m + max(0.5 * dn_m_s, 0.35)
            perim_ovf_s = max(4.0 * b_weir, 2.0 * math.sqrt(area_det_s))
            h_s = h_init
            h_pk_s = h_s
            p_on_s = h_s >= p_st
            v_in = v_gr = v_bk = v_pm = v_ov = en_kwh = pk_kw = 0.0
            for k_step in range(n_sub_tot):
                qi = q_sub[k_step]
                ds = dt_sub[k_step]
                ht = tide_sub[k_step]
                if h_s >= p_st:
                    p_on_s = True
                elif h_s <= p_sp:
                    p_on_s = False
                qg = qb = 0.0
                if h_s > ht + 0.015 and h_s > w_cr:
                    qw = _forward_villemonte_weir_flow(h_s, ht, w_cr, b_weir)
                    qc = 0.66 * area_pipe_s * math.sqrt(2.0 * 9.80665 * max(0.0, h_s - max(ht, z_pipe_s) - 0.015))
                    qg = min(qw, qc)
                elif not with_flap_gate and ht > max(h_s + 0.015, w_cr):
                    qwr = _forward_villemonte_weir_flow(ht, h_s, w_cr, b_weir)
                    qcr = 0.66 * area_pipe_s * math.sqrt(2.0 * 9.80665 * max(0.0, ht - max(h_s, z_pipe_s)))
                    qb = min(qwr, qcr)
                qp = min(q_p_cap, max(0.0, ((h_s - (bottom_m + 0.12)) * area_det_s) / ds)) if (p_on_s and h_s > bottom_m + 0.12) else 0.0
                qo = (1.55 * perim_ovf_s * (h_s - top_wall_m) * math.sqrt(h_s - top_wall_m)) if h_s > top_wall_m else 0.0
                max_oq = ((h_s - bottom_m) * area_det_s) / ds + qi + qb
                tot_oq = qg + qp + qo
                if tot_oq > max_oq and tot_oq > 1e-12:
                    sc_f = max(0.0, max_oq) / tot_oq
                    qg *= sc_f
                    qp *= sc_f
                    qo *= sc_f
                if qp > 1e-9:
                    hd = max(2.2, max(ht, top_wall_m + 0.40) - h_s) + 1.15
                    pkw = (9.80665 * qp * hd) / eta_pump
                    pk_kw = max(pk_kw, pkw)
                    en_kwh += pkw * (ds / 3600.0)
                h_s += ((qi + qb - qg - qp - qo) * ds) / area_det_s
                h_pk_s = max(h_pk_s, h_s)
                v_in += qi * ds
                v_bk += qb * ds
                v_gr += qg * ds
                v_pm += qp * ds
                v_ov += qo * ds
            out_recs.append(dict(
                h_end=h_s, h_peak=h_pk_s, vol_in=v_in, vol_grav=v_gr,
                vol_back=v_bk, vol_pump=v_pm, vol_ovf=v_ov,
                energy_kwh=en_kwh, peak_pump_kw=pk_kw,
            ))
        return out_recs

    def _simulate_batch(
        cand_specs: Sequence[tuple[float, float, float, float, int, float]],
        *,
        forcing: tuple[list[float], list[float], list[float]],
        with_flap_gate: bool = True,
    ) -> list[dict[str, Any]]:
        metrics = _simulate_metrics(cand_specs, forcing=forcing, with_flap_gate=with_flap_gate)
        return [
            _format_candidate_record(*cand, **stats, with_flap_gate=with_flap_gate)
            for cand, stats in zip(cand_specs, metrics, strict=True)
        ]

    # Build full candidate design space
    vol_base = max(180.0, total_storm_vol_m3)
    vol_candidates = sorted(
        {
            round(vol_base * frac, -1)
            for frac in (0.18, 0.25, 0.34, 0.45, 0.58, 0.72, 0.88, 1.05)
        }
    )
    crest_candidates = [
        round(bottom_m + f_c * eff_depth_m, 2)
        for f_c in (0.28, 0.45, 0.62)
    ]
    pump_configs = (
        (0.50, 0.18, 0.55),
        (0.68, 0.22, 0.42),
        (0.80, 0.25, 0.30),
        (0.86, 0.28, 0.68),
    )
    dn_candidates = (600, 800, 1000, 1200, 1500)

    all_cands: list[tuple[float, float, float, float, int, float]] = []
    for v_cand in vol_candidates:
        for w_cr in crest_candidates:
            for st_f, sp_f, pq_f in pump_configs:
                p_st = round(min(max_safe_level - 0.12, bottom_m + st_f * eff_depth_m), 2)
                p_sp = round(max(bottom_m + 0.18, bottom_m + sp_f * eff_depth_m), 2)
                if p_st <= p_sp + 0.15:
                    continue
                q_p = max(0.08, pq_f * peak_q_in)
                for dn_c in dn_candidates:
                    all_cands.append((v_cand, w_cr, p_st, p_sp, dn_c, q_p))

    evaluated_count = len(all_cands)
    feasible_designs: list[dict[str, Any]] = []
    best_infeasible_cand: dict[str, Any] | None = None

    # Early infeasibility check if initial basin water level already violates required freeboard (`h_init > max_safe_level`)
    if h_init <= max_safe_level + 1e-6 and all_cands:
        # Deduplicate hydraulically identical flap-gate DN trajectories when:
        # (a) low tide never drops below max_safe_level (gravity culvert never opens -> DN600 strictly dominates larger DNs), or
        # (b) no tidal submergence risk (`tide_high <= min(crest_candidates)`) and culvert throat capacity exceeds max free-weir flow!
        rep_specs: list[tuple[float, float, float, float, int, float]] = []
        rep_key_to_idx: dict[tuple[float, float, float, float, int], int] = {}
        cand_to_rep_idx: list[int] = []
        no_backflow_risk = tide_high <= min(crest_candidates) - 0.02
        always_submerged_closed = tide_low >= max_safe_level

        for v_c, w_c, ps_c, pp_c, dn_c, qp_c in all_cands:
            if always_submerged_closed:
                eff_dn_key = 600
            elif no_backflow_risk:
                max_hw = max(0.0, max_safe_level - w_c)
                qw_max = 1.84 * b_weir * max_hw * math.sqrt(max_hw)
                dn_m_c = float(dn_c) / 1000.0
                dh_c_min = max(0.05, w_c - (bottom_m + max(0.5 * dn_m_c, 0.35)))
                qc_cap = 0.66 * (0.25 * math.pi * dn_m_c * dn_m_c) * math.sqrt(2.0 * 9.80665 * dh_c_min)
                eff_dn_key = 0 if qc_cap >= qw_max * 1.15 else dn_c
            else:
                eff_dn_key = dn_c
            rkey = (v_c, w_c, ps_c, pp_c, eff_dn_key)
            r_idx = rep_key_to_idx.get(rkey)
            if r_idx is None:
                r_idx = len(rep_specs)
                rep_key_to_idx[rkey] = r_idx
                rep_specs.append((v_c, w_c, ps_c, pp_c, dn_c, qp_c))
            cand_to_rep_idx.append(r_idx)

        fine_grid = _subdivisions(10.0)
        fine_forcing = _build_substep_forcing(fine_grid)
        if total_dur_min > 240.0 and len(rep_specs) > 32:
            # Identical interval counts, including any short final interval, imply identical
            # midpoint tides, step lengths and inflows within this one storm.
            coarse_dt = max(120.0, (total_dur_min * 60.0) / 360.0)
            coarse_grid = _subdivisions(coarse_dt)
            coarse_forcing = fine_forcing if coarse_grid == fine_grid else _build_substep_forcing(coarse_grid)
            # Keep all raw metrics, but round only the four values used for ranking.
            # The selected designs still receive the full feasibility and mass-balance checks.
            coarse_res = _simulate_metrics(rep_specs, forcing=coarse_forcing)
            expanded_coarse: list[tuple[float, float, int]] = []
            for c_i, cand in enumerate(all_cands):
                idx = cand_to_rep_idx[c_i]
                stats = coarse_res[idx]
                if round(top_wall_m - stats["h_peak"], 4) >= req_freeboard - 0.12 and round(stats["vol_ovf"], 6) <= 5.0:
                    vol, _, _, _, dn, cap = rep_specs[idx]
                    cost = round(_capex(vol, dn, cap, stats["peak_pump_kw"]), 2)
                    adj_capex = cost - _flap_cost(dn) + _flap_cost(cand[4])
                    expanded_coarse.append((adj_capex, round(stats["energy_kwh"], 4), c_i))

            expanded_coarse.sort()
            fine_indices: list[int] = []
            best_en = float("inf")
            for _, energy, c_i in expanded_coarse:
                if energy < best_en - 1e-4 or len(fine_indices) < 12:
                    fine_indices.append(c_i)
                    best_en = min(best_en, energy)
                if len(fine_indices) >= 24:
                    break
            if not fine_indices:
                fine_indices = list(range(min(16, len(all_cands))))
            # Reuse only full matches of every inflow, duration, tidal stage and design field.
            # A shortened last interval or a shared hydraulic representative with another
            # pipe diameter requires its own fine run. Preserve the single-design scalar path.
            if len(fine_indices) >= 2 and fine_forcing is coarse_forcing and all(
                all_cands[i] == rep_specs[cand_to_rep_idx[i]] for i in fine_indices
            ):
                fine_res = [
                    _format_candidate_record(*all_cands[i], **coarse_res[cand_to_rep_idx[i]]) for i in fine_indices
                ]
            else:
                fine_res = _simulate_batch([all_cands[i] for i in fine_indices], forcing=fine_forcing)
            for sim in fine_res:
                if sim["feasible"]:
                    feasible_designs.append(sim)
                elif best_infeasible_cand is None or sim["min_freeboard_m"] > best_infeasible_cand["min_freeboard_m"]:
                    best_infeasible_cand = sim
        else:
            rep_res = _simulate_batch(rep_specs, forcing=fine_forcing)
            for c_i, (v_c, w_c, ps_c, pp_c, dn_c, qp_c) in enumerate(all_cands):
                base_r = rep_res[cand_to_rep_idx[c_i]]
                if base_r["flap_gate_dn_mm"] == dn_c:
                    sim = base_r
                else:
                    flap_c = _flap_cost(dn_c)
                    base_flap = _flap_cost(base_r["flap_gate_dn_mm"])
                    new_capex = round(base_r["capex_cny"] - base_flap + flap_c, 2)
                    new_lc = round(new_capex + design_storms_lifecycle * electricity_cny_kwh * base_r["pumping_energy_kwh"], 2)
                    sim = {**base_r, "flap_gate_dn_mm": int(dn_c), "capex_cny": new_capex, "lifecycle_cost_cny": new_lc}
                if sim["feasible"]:
                    feasible_designs.append(sim)
                elif best_infeasible_cand is None or sim["min_freeboard_m"] > best_infeasible_cand["min_freeboard_m"]:
                    best_infeasible_cand = sim

        # Guarantee feasibility under extreme 100-yr cloudbursts via adaptive expansion if initial h_init is safe
        if not feasible_designs:
            fb_specs = [
                (
                    round(vol_base * mul_v, -1),
                    round(bottom_m + 0.35 * eff_depth_m, 2),
                    round(bottom_m + 0.50 * eff_depth_m, 2),
                    round(bottom_m + 0.20 * eff_depth_m, 2),
                    1200,
                    max(0.25, 0.85 * peak_q_in),
                )
                for mul_v in (1.25, 1.60, 2.10)
            ]
            fb_res = _simulate_batch(fb_specs, forcing=fine_forcing)
            evaluated_count += len(fb_res)
            for sim_fb in fb_res:
                if sim_fb["feasible"]:
                    feasible_designs.append(sim_fb)
                    break
                if best_infeasible_cand is None or sim_fb["min_freeboard_m"] > best_infeasible_cand["min_freeboard_m"]:
                    best_infeasible_cand = sim_fb
    elif all_cands:
        # Evaluate 1 diagnostic candidate so infeasible report includes concrete water-level diagnostics
        diag_res = _simulate_batch([all_cands[-1]], forcing=_build_substep_forcing(_subdivisions(15.0)))
        evaluated_count = 1
        best_infeasible_cand = diag_res[0] if diag_res else None

    # Extract non-dominated Pareto frontier in `(capex_cny, pumping_energy_kwh)`
    sorted_by_capex = sorted(feasible_designs, key=lambda d: (d["capex_cny"], d["pumping_energy_kwh"]))
    pareto_front: list[dict[str, Any]] = []
    min_energy_so_far = float("inf")
    for cand in sorted_by_capex:
        if cand["pumping_energy_kwh"] < min_energy_so_far - 1e-6:
            pareto_front.append(cand)
            min_energy_so_far = cand["pumping_energy_kwh"]

    if not pareto_front:
        reason_zh = (
            f"初始水位 ({h_init:.2f} m) 已超过最高安全允许水位 ({max_safe_level:.2f} m = 池顶 {top_wall_m:.2f} m - 安全超高 {req_freeboard:.2f} m)"
            if h_init > max_safe_level + 1e-6
            else "在给定池顶标高、入流洪峰与外江潮位边界条件下无满足零溢流及最小安全超高的可行调蓄方案"
        )
        return {
            "schema_version": "cad-storm-detention-optimization/v1",
            "status": "infeasible",
            "passed": False,
            "ground_elevation_m": ground_m,
            "elevation_datum": elevation_datum or ("相对标高" if abs(ground_m) < 1e-6 else "绝对高程"),
            "evaluated_candidates": evaluated_count,
            "candidates_evaluated": evaluated_count,
            "feasible_candidates": 0,
            "feasible_count": 0,
            "pareto_count": 0,
            "pareto_front": [],
            "optimal_design": None,
            "best_effort_design": best_infeasible_cand,
            "design_storm": storm_meta,
            "tidal_boundary": {
                "high_tide_m": round(tide_high, 3),
                "low_tide_m": round(tide_low, 3),
            },
            "message_zh": f"暴雨调蓄多目标寻优无可行解：{reason_zh}。",
        }

    optimal = min(pareto_front, key=lambda d: d["lifecycle_cost_cny"])
    no_flap_baseline = _simulate_batch(
        [
            (
                optimal["detention_volume_m3"],
                optimal["weir_crest_m"],
                optimal["pump_start_m"],
                optimal["pump_stop_m"],
                optimal["flap_gate_dn_mm"],
                optimal["pump_capacity_m3_s"],
            )
        ],
        forcing=fine_forcing,
        with_flap_gate=False,
    )[0]

    return {
        "schema_version": "cad-storm-detention-optimization/v1",
        "status": "passed",
        "passed": True,
        "ground_elevation_m": ground_m,
        "elevation_datum": elevation_datum or ("相对标高" if abs(ground_m) < 1e-6 else "绝对高程"),
        "evaluated_candidates": evaluated_count,
        "candidates_evaluated": evaluated_count,
        "feasible_candidates": len(feasible_designs),
        "feasible_count": len(feasible_designs),
        "pareto_count": len(pareto_front),
        "detention_volume_m3": optimal["detention_volume_m3"],
        "weir_crest_m": optimal["weir_crest_m"],
        "pump_start_m": optimal["pump_start_m"],
        "pump_stop_m": optimal["pump_stop_m"],
        "flap_gate_dn_mm": optimal["flap_gate_dn_mm"],
        "capex_cny": optimal["capex_cny"],
        "pumping_energy_kwh": optimal["pumping_energy_kwh"],
        "lifecycle_cost_cny": optimal["lifecycle_cost_cny"],
        "total_overflow_volume_m3": optimal["total_overflow_volume_m3"],
        "backflow_volume_m3": optimal["backflow_volume_m3"],
        "mass_balance_error_m3": optimal["mass_balance_error_m3"],
        "optimal_design": optimal,
        "pareto_front": pareto_front,
        "design_storm": storm_meta,
        "tidal_boundary": {
            "high_tide_m": round(tide_high, 3),
            "low_tide_m": round(tide_low, 3),
        },
        "baseline_without_flap_gate": {
            "backflow_volume_m3": no_flap_baseline["backflow_volume_m3"],
            "overflow_volume_m3": no_flap_baseline["total_overflow_volume_m3"],
            "prevented_backflow_volume_m3": round(
                max(0.0, no_flap_baseline["backflow_volume_m3"] - optimal["backflow_volume_m3"]),
                4,
            ),
        },
    }
