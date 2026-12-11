"""Unified topological data model for multi-story building hot-water heating systems.

Serves as the single source of truth across floor plans, oblique axonometric system
diagrams, and equipment/material schedules so riser IDs, radiator counts, pipe
diameters, elevations, slopes, and valve counts never drift between sheets.
"""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, field, replace
import json
import math
from pathlib import Path
import re
from statistics import median
from typing import Any, Literal

_FLOOR_ZH_MAP: dict[int, str] = {
    1: "首层",
    2: "二层",
    3: "三层",
    4: "四层",
    5: "五层",
    6: "六层",
    7: "七层",
    8: "八层",
    9: "九层",
    10: "十层",
    11: "十一层",
    12: "十二层",
}

_FLOOR_NUM_PREFIX_ZH: dict[int, str] = {
    1: "一",
    2: "二",
    3: "三",
    4: "四",
    5: "五",
    6: "六",
    7: "七",
    8: "八",
    9: "九",
    10: "十",
    11: "十一",
    12: "十二",
}


def floor_number_zh(floor_num: int) -> str:
    return _FLOOR_ZH_MAP.get(int(floor_num), f"{int(floor_num)}层")


def format_floor_span_plan_title_zh(floors: list[int] | tuple[int, ...]) -> str:
    """Format GB/T 50114 floor-plan sheet title for a single floor (`二层供暖平面图`) or span (`二至四层供暖平面图`)."""
    ordered = sorted({int(f) for f in floors if int(f) >= 1})
    if not ordered:
        return "首层供暖平面图"
    if len(ordered) == 1:
        return f"{floor_number_zh(ordered[0])}供暖平面图"
    f_lo, f_hi = ordered[0], ordered[-1]
    lo_prefix = _FLOOR_NUM_PREFIX_ZH.get(f_lo, str(f_lo))
    return f"{lo_prefix}至{floor_number_zh(f_hi)}供暖平面图"


# Standard GB/T 3091 / GB 50736 hot-water heating steel pipe schedule (`DN15..DN150`):
# `(dn_label, inner_diameter_mm, max_main_velocity_m_s, max_riser_velocity_m_s)`
HVAC_STEEL_PIPE_TABLE: tuple[tuple[str, float, float, float], ...] = (
    ("DN15", 15.7, 0.80, 0.75),
    ("DN20", 21.2, 0.90, 0.85),
    ("DN25", 27.0, 1.00, 0.95),
    ("DN32", 35.7, 1.10, 1.00),
    ("DN40", 41.6, 1.20, 1.10),
    ("DN50", 53.0, 1.20, 1.20),
    ("DN65", 68.8, 1.35, 1.20),
    ("DN80", 80.8, 1.40, 1.20),
    ("DN100", 106.0, 1.45, 1.20),
    ("DN125", 131.0, 1.50, 1.20),
    ("DN150", 156.0, 1.50, 1.20),
)
_PIPE_TABLE_BY_DN: dict[str, tuple[float, float, float]] = {
    dn: (d_mm, v_main, v_riser) for dn, d_mm, v_main, v_riser in HVAC_STEEL_PIPE_TABLE
}
_HYDRAULIC_FALSE_LE_RE = re.compile(
    r"(?P<a>\d+(?:\.\d+)?)\s*(?P<u1>m/s|Pa/m)?\s*(?:≤|<=)\s*(?P<b>\d+(?:\.\d+)?)\s*(?P<u2>m/s|Pa/m)"
)


def evaluate_hvac_pipe_hydraulics(
    dn: str,
    flow_kg_h: float,
    *,
    is_main: bool = True,
    max_specific_friction_pa_m: float = 70.0,
) -> dict[str, Any] | None:
    """Evaluate actual water velocity `v` (m/s) and specific friction `Rm` (Pa/m) for a given `DN` and mass flow."""
    dn_key = str(dn or "").strip().upper()
    if dn_key in _PIPE_TABLE_BY_DN:
        d_mm, v_lim_main, v_lim_riser = _PIPE_TABLE_BY_DN[dn_key]
    else:
        m_dn = re.fullmatch(r"DN([1-9]\d*)", dn_key)
        if not m_dn:
            return None
        nom_mm = int(m_dn.group(1))
        d_mm = float(nom_mm)
        v_lim_main = 1.50 if nom_mm >= 125 else 1.20
        v_lim_riser = 1.20

    v_cap = v_lim_main if is_main else v_lim_riser
    g = max(0.0, float(flow_kg_h))
    if g <= 1e-6:
        return {
            "dn": dn_key,
            "inner_diameter_mm": d_mm,
            "velocity_m_s": 0.0,
            "specific_friction_pa_m": 0.0,
            "max_velocity_m_s": round(v_cap, 3),
            "max_specific_friction_pa_m": round(float(max_specific_friction_pa_m), 2),
            "within_limits": True,
        }

    rho = 982.0
    nu = 0.465e-6
    k_rough = 0.0002
    q_m3_s = g / (3600.0 * rho)
    d_m = d_mm / 1000.0
    area = 0.25 * math.pi * d_m * d_m
    v = q_m3_s / area
    re_num = max(2300.0, (v * d_m) / nu)
    friction_f = 0.11 * ((k_rough / d_m) + (68.0 / re_num)) ** 0.25
    rm_pa_m = friction_f * (1.0 / d_m) * (0.5 * rho * v * v)
    within_ok = bool(v <= v_cap + 1e-3 and rm_pa_m <= max_specific_friction_pa_m + 0.05)
    return {
        "dn": dn_key,
        "inner_diameter_mm": d_mm,
        "velocity_m_s": round(v, 3),
        "specific_friction_pa_m": round(rm_pa_m, 2),
        "max_velocity_m_s": round(v_cap, 3),
        "max_specific_friction_pa_m": round(float(max_specific_friction_pa_m), 2),
        "within_limits": within_ok,
    }


def is_direct_return_model(model: "HeatingNetworkModel") -> bool:
    """Return True when `model` specifies direct-return (`异程式` / `direct` / `direct_return`) piping."""
    raw_arr = str(
        model.parameters.get("return_arrangement")
        or model.parameters.get("piping_arrangement")
        or ""
    ).strip()
    if "异程" in raw_arr or raw_arr.lower() in {"direct", "direct_return", "direct-return"}:
        return True
    if "同程" in raw_arr or raw_arr.lower() in {"reverse", "reverse_return", "reverse-return"}:
        return False
    sys_type_s = str(model.parameters.get("system_type") or "").strip()
    return "异程" in sys_type_s and "同程" not in sys_type_s


_INTERFLOOR_SEG_RE = re.compile(r"^(?P<fa>\d+)F_to_(?P<fb>\d+)F$", re.IGNORECASE)
_DN_NOMINAL_RE = re.compile(r"^DN([1-9]\d*)$")


def _parse_nominal_dn_mm(dn: str) -> int | None:
    m = _DN_NOMINAL_RE.fullmatch(str(dn or "").strip().upper())
    return int(m.group(1)) if m else None


def _estimate_riser_segment_flows(
    model: "HeatingNetworkModel",
    riser: "RiserGroupNode",
) -> list[tuple[str, str, float]]:
    """Return `[(seg_key, dn_str, flow_kg_h), ...]` for every entry in `riser.diameters_by_segment`."""
    if not riser.diameters_by_segment:
        return []
    g_riser = float(riser.flow_kg_h)
    if g_riser <= 0.0 and riser.heat_load_w > 0:
        try:
            dt = float(model.parameters.get("supply_temp_c", 75.0)) - float(model.parameters.get("return_temp_c", 50.0))
        except (TypeError, ValueError):
            dt = 0.0
        if math.isfinite(dt) and dt > 0.0:
            g_riser = (3600.0 * (float(riser.heat_load_w) / 1000.0)) / (4.187 * dt)

    floor_weights: dict[int, float] = {}
    for fk, sec_v in (riser.sections_by_floor or {}).items():
        m_fl = re.fullmatch(r"(\d+)F", str(fk).strip(), flags=re.IGNORECASE)
        if m_fl and float(sec_v) > 0:
            floor_weights[int(m_fl.group(1))] = float(sec_v)
    if not floor_weights:
        for rad in model.radiators:
            if rad.riser_id == riser.riser_id and int(rad.floor) >= 1 and rad.total_sections > 0:
                floor_weights[int(rad.floor)] = floor_weights.get(int(rad.floor), 0.0) + float(rad.total_sections)
    if not floor_weights:
        fls = list(riser.floors_served) if riser.floors_served else model.inferred_floors()
        for fl in fls:
            if int(fl) >= 1:
                floor_weights[int(fl)] = 1.0

    total_w = sum(floor_weights.values())
    max_fl_served = max(floor_weights.keys()) if floor_weights else 5
    min_fl_served = min(floor_weights.keys()) if floor_weights else 1

    parsed_inter: list[tuple[int, int, str, str, int | None]] = []
    other_items: list[tuple[str, str]] = []
    conn_modes: set[str] = set()
    fallback_trunk_modes: set[str] = set()
    for seg_k, dn_s in riser.diameters_by_segment.items():
        sk_clean = str(seg_k).strip()
        m_if = _INTERFLOOR_SEG_RE.fullmatch(sk_clean)
        if m_if:
            fa, fb = int(m_if.group("fa")), int(m_if.group("fb"))
            parsed_inter.append((max(fa, fb), min(fa, fb), sk_clean, str(dn_s), _parse_nominal_dn_mm(str(dn_s))))
            continue
        other_items.append((sk_clean, str(dn_s)))
        m_top_feed = re.fullmatch(r"(?:main|trunk)_to_(\d+)F", sk_clean, flags=re.IGNORECASE)
        m_bot_coll = re.fullmatch(r"(\d+)F_to_(?:main|trunk)", sk_clean, flags=re.IGNORECASE)
        if m_top_feed:
            fl_t = int(m_top_feed.group(1))
            conn_modes.add("supply" if fl_t > min_fl_served or fl_t >= max_fl_served else "return")
        elif m_bot_coll:
            fl_b = int(m_bot_coll.group(1))
            conn_modes.add("return" if fl_b <= min_fl_served or fl_b < max_fl_served else "supply")
        elif "main" in sk_clean.lower() or "trunk" in sk_clean.lower():
            fallback_trunk_modes.add("return")

    # Sort inter-floor segments deterministically top-to-bottom so dict insertion order never affects results
    parsed_inter.sort(key=lambda item: (-item[0], -item[1], item[2]))

    conv_mode: str | None = None
    if len(conn_modes) == 1:
        conv_mode = next(iter(conn_modes))
    elif not conn_modes and len(fallback_trunk_modes) == 1:
        conv_mode = next(iter(fallback_trunk_modes))

    rid_clean = str(riser.riser_id or "").strip()
    is_return_riser_id = bool(re.match(r"^(?:H\d|HL\d|RL\d|RET)", rid_clean, flags=re.IGNORECASE)) or ("回" in rid_clean)
    is_supply_riser_id = bool(re.match(r"^(?:G\d|GL\d|SL\d|SUP)", rid_clean, flags=re.IGNORECASE)) or ("供" in rid_clean)
    sys_txt = f"{model.parameters.get('system_type', '')} {' '.join(model.design_notes)}"

    if conv_mode is None:
        if is_return_riser_id:
            if "下回" in sys_txt or "上供" in sys_txt:
                conv_mode = "return"
            elif "上回" in sys_txt or "下供" in sys_txt:
                conv_mode = "supply"
        elif is_supply_riser_id:
            if "上供" in sys_txt:
                conv_mode = "supply"
            elif "下供" in sys_txt:
                conv_mode = "return"

    if conv_mode is None:
        if "上供" in sys_txt:
            conv_mode = "supply"
        elif "下供" in sys_txt:
            conv_mode = "return"
        else:
            noms_tb = [nom for _fh, _fl, _sk, _dn, nom in parsed_inter if nom is not None]
            if len(noms_tb) >= 2:
                non_inc = all(noms_tb[k] >= noms_tb[k + 1] for k in range(len(noms_tb) - 1))
                non_dec = all(noms_tb[k] <= noms_tb[k + 1] for k in range(len(noms_tb) - 1))
                if non_inc and noms_tb[0] > noms_tb[-1]:
                    conv_mode = "supply"
                elif non_dec and noms_tb[0] < noms_tb[-1]:
                    conv_mode = "return"
                elif non_inc and non_dec:
                    conv_mode = "supply"
                else:
                    conv_mode = "envelope"
            else:
                conv_mode = "supply"

    out: list[tuple[str, str, float]] = []
    for fl_hi, fl_lo, seg_k, dn_s, _nom in parsed_inter:
        if g_riser <= 0.0 or total_w <= 0.0:
            flow_seg = max(0.0, g_riser)
        else:
            w_supply = sum(w for fl, w in floor_weights.items() if fl <= fl_lo)
            w_return = sum(w for fl, w in floor_weights.items() if fl >= fl_hi)
            if conv_mode == "supply":
                w_eff = w_supply if w_supply > 0.0 else total_w
            elif conv_mode == "return":
                w_eff = w_return if w_return > 0.0 else total_w
            else:
                w_eff = max(w_supply, w_return)
                if w_eff <= 0.0:
                    w_eff = total_w
            flow_seg = g_riser * (w_eff / total_w)
        out.append((seg_k, dn_s, round(flow_seg, 2)))

    for seg_k, dn_s in other_items:
        out.append((seg_k, dn_s, round(max(0.0, g_riser), 2)))
    return out


def audit_model_pipe_hydraulics_and_balance(
    model: "HeatingNetworkModel",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Verify every pipe segment's `DN` format, active positive flow, nodal/trunk mass balance, riser taper, and GB 50736 caps.

    Returns `(issues, unverified_segments)` so segments with invalid `DN` or non-positive active flow remain explicitly
    marked `"unverified"` instead of being silently skipped.
    """
    try:
        max_main_rm = float(model.parameters.get("max_specific_friction_pa_m", 70.0) or 70.0)
    except (TypeError, ValueError):
        max_main_rm = 70.0
    try:
        max_riser_rm = float(
            model.parameters.get("max_riser_specific_friction_pa_m", max(150.0, max_main_rm)) or max(150.0, max_main_rm)
        )
    except (TypeError, ValueError):
        max_riser_rm = max(150.0, max_main_rm)

    exceeded: list[dict[str, Any]] = []
    unverified_segments: list[dict[str, Any]] = []
    invalid_dn_segments: list[dict[str, Any]] = []
    negative_flow_segments: list[dict[str, Any]] = []
    zero_active_flow_segments: list[dict[str, Any]] = []
    taper_inversions: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_invalid_ids: set[str] = set()

    explicit_exc = model.parameters.get("hydraulic_exceedances")
    if isinstance(explicit_exc, list):
        for item in explicit_exc:
            if isinstance(item, dict):
                sid = str(item.get("segment_id") or "")
                if sid:
                    seen_ids.add(sid)
                exceeded.append(dict(item))
    elif bool(model.parameters.get("hydraulic_sizing_exceeded")):
        exceeded.append({"segment_id": "PARAMETERS", "reason": "hydraulic_sizing_exceeded"})

    main_roles = {"entrance_supply_riser", "supply_main", "return_main", "total_return_main"}
    active_roles = main_roles | {"riser_supply", "riser_return", "branch_supply", "branch_return"}
    has_active_demand = bool(model.radiators or model.risers or model.effective_heat_load_kw() > 0.0)

    for seg in model.pipe_segments:
        is_m = seg.role in main_roles
        rm_cap = max_main_rm if is_m else max_riser_rm
        try:
            raw_flow = float(seg.flow_kg_h)
        except (TypeError, ValueError):
            raw_flow = float("nan")

        is_neg_or_nan = (not math.isfinite(raw_flow)) or raw_flow < 0.0
        is_zero_active = (not is_neg_or_nan) and (seg.role in active_roles and has_active_demand and raw_flow <= 0.0)
        if is_neg_or_nan:
            rec_nf = {
                "segment_id": seg.segment_id,
                "role": seg.role,
                "dn": seg.dn,
                "flow_kg_h": seg.flow_kg_h,
                "status": "unverified",
                "reason": "negative_or_nonfinite_pipe_flow",
            }
            negative_flow_segments.append(rec_nf)
            unverified_segments.append(rec_nf)
        elif is_zero_active:
            rec_zf = {
                "segment_id": seg.segment_id,
                "role": seg.role,
                "dn": seg.dn,
                "flow_kg_h": seg.flow_kg_h,
                "status": "unverified",
                "reason": "non_positive_active_pipe_flow",
            }
            zero_active_flow_segments.append(rec_zf)
            unverified_segments.append(rec_zf)

        eval_flow = abs(raw_flow) if math.isfinite(raw_flow) else 0.0
        hyd = evaluate_hvac_pipe_hydraulics(
            seg.dn,
            eval_flow,
            is_main=is_m,
            max_specific_friction_pa_m=rm_cap,
        )
        if hyd is None:
            if seg.segment_id not in seen_invalid_ids:
                seen_invalid_ids.add(seg.segment_id)
                rec_dn = {
                    "segment_id": seg.segment_id,
                    "role": seg.role,
                    "dn": seg.dn,
                    "flow_kg_h": seg.flow_kg_h,
                    "status": "unverified",
                    "reason": "invalid_or_unset_dn",
                }
                invalid_dn_segments.append(rec_dn)
                unverified_segments.append(rec_dn)
            continue
        if eval_flow <= 0.0 or seg.segment_id in seen_ids:
            continue
        if not hyd["within_limits"]:
            seen_ids.add(seg.segment_id)
            exceeded.append(
                {
                    "segment_id": seg.segment_id,
                    "role": seg.role,
                    "dn": seg.dn,
                    "flow_kg_h": seg.flow_kg_h,
                    "velocity_m_s": hyd["velocity_m_s"],
                    "max_velocity_m_s": hyd["max_velocity_m_s"],
                    "specific_friction_pa_m": hyd["specific_friction_pa_m"],
                    "max_specific_friction_pa_m": hyd["max_specific_friction_pa_m"],
                }
            )

    for rad in model.radiators:
        if rad.branch_dn and evaluate_hvac_pipe_hydraulics(rad.branch_dn, 0.0, is_main=False) is None:
            rad_key = f"{rad.node_id}:branch_dn"
            if rad_key not in seen_invalid_ids:
                seen_invalid_ids.add(rad_key)
                invalid_dn_segments.append(
                    {"segment_id": rad_key, "role": "radiator_branch_dn", "dn": rad.branch_dn, "flow_kg_h": 0.0}
                )

    for riser in model.risers:
        if riser.balancing_valve_dn and evaluate_hvac_pipe_hydraulics(riser.balancing_valve_dn, 0.0, is_main=False) is None:
            bv_key = f"{riser.riser_id}:balancing_valve_dn"
            if bv_key not in seen_invalid_ids:
                seen_invalid_ids.add(bv_key)
                invalid_dn_segments.append(
                    {
                        "segment_id": bv_key,
                        "role": "balancing_valve_dn",
                        "dn": riser.balancing_valve_dn,
                        "flow_kg_h": riser.flow_kg_h,
                    }
                )

        seg_flows = _estimate_riser_segment_flows(model, riser)
        for seg_key, seg_dn, seg_flow in seg_flows:
            r_seg_id = f"{riser.riser_id}:{seg_key}"
            hyd_r = evaluate_hvac_pipe_hydraulics(
                seg_dn,
                seg_flow,
                is_main=False,
                max_specific_friction_pa_m=max_riser_rm,
            )
            if hyd_r is None:
                if r_seg_id not in seen_invalid_ids:
                    seen_invalid_ids.add(r_seg_id)
                    invalid_dn_segments.append(
                        {
                            "segment_id": r_seg_id,
                            "role": "riser_segment",
                            "dn": seg_dn,
                            "flow_kg_h": seg_flow,
                        }
                    )
                continue
            if seg_flow <= 0.0 or r_seg_id in seen_ids:
                continue
            if not hyd_r["within_limits"]:
                seen_ids.add(r_seg_id)
                exceeded.append(
                    {
                        "segment_id": r_seg_id,
                        "role": "riser_segment",
                        "dn": seg_dn,
                        "flow_kg_h": seg_flow,
                        "velocity_m_s": hyd_r["velocity_m_s"],
                        "max_velocity_m_s": hyd_r["max_velocity_m_s"],
                        "specific_friction_pa_m": hyd_r["specific_friction_pa_m"],
                        "max_specific_friction_pa_m": hyd_r["max_specific_friction_pa_m"],
                    }
                )

        # Check riser DN monotonicity against segment flow: larger flow must never use a smaller nominal DN!
        valid_sf = [
            (sk, sdn, sfl, _parse_nominal_dn_mm(sdn))
            for sk, sdn, sfl in seg_flows
            if _parse_nominal_dn_mm(sdn) is not None and sfl > 0.0
        ]
        for i_sf in range(len(valid_sf)):
            for j_sf in range(i_sf + 1, len(valid_sf)):
                sk_a, sdn_a, sfl_a, nom_a = valid_sf[i_sf]
                sk_b, sdn_b, sfl_b, nom_b = valid_sf[j_sf]
                assert nom_a is not None and nom_b is not None
                if (sfl_a > sfl_b + 1e-3 and nom_a < nom_b) or (sfl_b > sfl_a + 1e-3 and nom_b < nom_a):
                    taper_inversions.append(
                        {
                            "riser_id": riser.riser_id,
                            "segment_a": f"{sk_a}({sdn_a}@{sfl_a}kg/h)",
                            "segment_b": f"{sk_b}({sdn_b}@{sfl_b}kg/h)",
                        }
                    )
                    break
            if any(t["riser_id"] == riser.riser_id for t in taper_inversions):
                break
        if not any(t["riser_id"] == riser.riser_id for t in taper_inversions):
            # Also catch non-monotonic zig-zag inter-floor DNs even when symmetric envelope flows tie
            inter_tb: list[tuple[int, int, str, str, int]] = []
            for sk_r, sdn_r in riser.diameters_by_segment.items():
                m_if_r = _INTERFLOOR_SEG_RE.fullmatch(str(sk_r).strip())
                nom_r = _parse_nominal_dn_mm(str(sdn_r))
                if m_if_r and nom_r is not None:
                    fa_r, fb_r = int(m_if_r.group("fa")), int(m_if_r.group("fb"))
                    inter_tb.append((max(fa_r, fb_r), min(fa_r, fb_r), str(sk_r).strip(), str(sdn_r), nom_r))
            inter_tb.sort(key=lambda item: (-item[0], -item[1], item[2]))
            if len(inter_tb) >= 3:
                noms_only = [it[4] for it in inter_tb]
                non_inc_r = all(noms_only[k] >= noms_only[k + 1] for k in range(len(noms_only) - 1))
                non_dec_r = all(noms_only[k] <= noms_only[k + 1] for k in range(len(noms_only) - 1))
                if not non_inc_r and not non_dec_r:
                    taper_inversions.append(
                        {
                            "riser_id": riser.riser_id,
                            "segment_a": f"{inter_tb[0][2]}({inter_tb[0][3]})",
                            "segment_b": f"{inter_tb[1][2]}({inter_tb[1][3]})",
                        }
                    )

    false_claims: list[str] = []
    for txt in (*model.design_notes, *(e.remark for e in model.schedule_entries)):
        for m_ineq in _HYDRAULIC_FALSE_LE_RE.finditer(str(txt)):
            if float(m_ineq.group("a")) > float(m_ineq.group("b")) + 1e-6:
                false_claims.append(m_ineq.group(0))

    issues_out: list[dict[str, Any]] = []
    if invalid_dn_segments:
        bad0 = invalid_dn_segments[0]
        issues_out.append(
            {
                "code": "INVALID_PIPE_DIAMETER_FORMAT",
                "severity": "error",
                "invalid_count": len(invalid_dn_segments),
                "invalid_segments": invalid_dn_segments[:20],
                "message": (
                    f"检测到 {len(invalid_dn_segments)} 处非法公称管径格式（应为标准 DN+正整数，如 DN25；"
                    f"首项：{bad0['segment_id']} 管径={bad0['dn']!r}）"
                ),
            }
        )

    if exceeded or false_claims:
        sample = exceeded[0] if exceeded else {}
        sample_desc = (
            f"{sample.get('segment_id')} ({sample.get('dn')}: v={sample.get('velocity_m_s')}m/s > {sample.get('max_velocity_m_s')}m/s, "
            f"Rm={sample.get('specific_friction_pa_m')}Pa/m)"
            if "velocity_m_s" in sample
            else (false_claims[0] if false_claims else str(sample.get("segment_id", "unknown")))
        )
        issues_out.append(
            {
                "code": "HVAC_HYDRAULIC_LIMIT_EXCEEDED",
                "severity": "error",
                "exceeded_count": len(exceeded),
                "exceeded_segments": exceeded[:20],
                "false_inequality_claims": false_claims,
                "message": f"水力选径超限（共 {len(exceeded)} 段管网流速或比摩阻超出 GB 50736 上限，首项：{sample_desc}）",
            }
        )

    if negative_flow_segments:
        nf0 = negative_flow_segments[0]
        issues_out.append(
            {
                "code": "NEGATIVE_OR_INVALID_PIPE_FLOW",
                "severity": "error",
                "invalid_flow_count": len(negative_flow_segments),
                "invalid_flow_segments": negative_flow_segments[:20],
                "message": (
                    f"检测到 {len(negative_flow_segments)} 段管线流量为负值或非法数值"
                    f"（首项：{nf0['segment_id']} flow_kg_h={nf0['flow_kg_h']!r}）"
                ),
            }
        )

    if zero_active_flow_segments:
        zf0 = zero_active_flow_segments[0]
        issues_out.append(
            {
                "code": "HVAC_INVALID_PIPE_FLOW",
                "severity": "error",
                "unverified_count": len(zero_active_flow_segments),
                "unverified_segments": zero_active_flow_segments[:20],
                "message": (
                    f"存在 {len(zero_active_flow_segments)} 段运行管段流量为非正值"
                    f"（首项：{zf0['segment_id']} flow_kg_h={zf0['flow_kg_h']!r} kg/h），水力状态未验证"
                ),
            }
        )

    # Nodal & trunk-to-riser mass-flow conservation check across supply and return networks
    radiator_ids = {rad.node_id for rad in model.radiators if rad.node_id}
    flow_mismatches: list[dict[str, Any]] = []

    def _check_network_nodal_balance(
        net_name: str,
        allowed_roles: set[str],
        riser_leaf_role: str,
    ) -> None:
        in_edges: dict[str, list[PipeSegmentEdge]] = {}
        out_edges: dict[str, list[PipeSegmentEdge]] = {}
        for seg in model.pipe_segments:
            if seg.role not in allowed_roles:
                continue
            u = (seg.from_node or "").strip()
            v = (seg.to_node or "").strip()
            if not u or not v:
                continue
            out_edges.setdefault(u, []).append(seg)
            in_edges.setdefault(v, []).append(seg)

        for node_id in sorted(set(in_edges) & set(out_edges)):
            if node_id in {"THERMAL_ENTRANCE", ""} or node_id in radiator_ids:
                continue
            ins = in_edges[node_id]
            outs = out_edges[node_id]
            is_riser_shaft = all(e.role == riser_leaf_role for e in outs) or all(e.role == riser_leaf_role for e in ins)
            if is_riser_shaft:
                continue
            g_in = sum(float(e.flow_kg_h) for e in ins)
            g_out = sum(float(e.flow_kg_h) for e in outs)
            rel_tol = 0.03
            abs_tol = 8.0
            scale_g = max(abs(g_in), abs(g_out), 1.0)
            if abs(g_in - g_out) > max(abs_tol, rel_tol * scale_g):
                flow_mismatches.append(
                    {
                        "network": net_name,
                        "node": node_id,
                        "in_flow_kg_h": round(g_in, 2),
                        "out_flow_kg_h": round(g_out, 2),
                        "in_segments": [e.segment_id for e in ins],
                        "out_segments": [e.segment_id for e in outs],
                    }
                )

    if model.pipe_segments:
        _check_network_nodal_balance(
            "supply",
            {"entrance_supply_riser", "supply_main", "riser_supply", "branch_supply"},
            "branch_supply",
        )
        _check_network_nodal_balance(
            "return",
            {"branch_return", "riser_return", "return_main", "total_return_main"},
            "branch_return",
        )

        supp_main_segs = [s for s in model.pipe_segments if s.role in {"entrance_supply_riser", "supply_main"}]
        supp_targets = {(s.to_node or "").strip() for s in supp_main_segs if (s.to_node or "").strip()}
        root_supp_segs = [
            s
            for s in supp_main_segs
            if (s.from_node or "").strip() == "THERMAL_ENTRANCE"
            or ((s.from_node or "").strip() and (s.from_node or "").strip() not in supp_targets)
        ]
        if root_supp_segs and model.risers:
            trunk_supply_flow = sum(float(s.flow_kg_h) for s in root_supp_segs)
            riser_demand_flow = sum(float(r.flow_kg_h) for r in model.risers if r.flow_kg_h > 0)
            if riser_demand_flow > 0.0:
                tol_trunk = max(15.0, 0.06 * max(abs(trunk_supply_flow), riser_demand_flow))
                if abs(trunk_supply_flow - riser_demand_flow) > tol_trunk:
                    flow_mismatches.append(
                        {
                            "network": "supply_source",
                            "node": "THERMAL_ENTRANCE",
                            "trunk_flow_kg_h": round(trunk_supply_flow, 2),
                            "downstream_riser_sum_kg_h": round(riser_demand_flow, 2),
                            "root_segments": [s.segment_id for s in root_supp_segs],
                        }
                    )

    if flow_mismatches:
        m0 = flow_mismatches[0]
        issues_out.append(
            {
                "code": "HVAC_FLOW_BALANCE_MISMATCH",
                "severity": "error",
                "mismatch_count": len(flow_mismatches),
                "mismatches": flow_mismatches[:20],
                "message": (
                    f"干支管节点流量不守恒（共 {len(flow_mismatches)} 处，首项节点 {m0['node']}："
                    f"{m0.get('in_flow_kg_h', m0.get('trunk_flow_kg_h'))} vs "
                    f"{m0.get('out_flow_kg_h', m0.get('downstream_riser_sum_kg_h'))} kg/h）"
                ),
            }
        )

    if taper_inversions:
        ti0 = taper_inversions[0]
        issues_out.append(
            {
                "code": "RISER_DIAMETER_TAPER_INVERSION",
                "severity": "error",
                "inversions": taper_inversions,
                "message": (
                    f"立管分段管径与流量增减方向倒置（首项：{ti0['riser_id']} "
                    f"{ti0['segment_a']} vs {ti0['segment_b']}）"
                ),
            }
        )

    if len(model.risers) >= 2:
        eff_dps = [
            (r.riser_id, float(r.loop_dp_kpa) + max(0.0, float(r.balancing_dp_pa)) / 1000.0)
            for r in model.risers
            if math.isfinite(float(r.loop_dp_kpa)) and float(r.loop_dp_kpa) > 0.0
        ]
        if len(eff_dps) >= 2:
            max_dp = max(v for _, v in eff_dps)
            min_dp = min(v for _, v in eff_dps)
            imb_ratio = (max_dp - min_dp) / max(1e-6, max_dp)
            def _is_effective_balancing_valve(r_item: RiserGroupNode) -> bool:
                bal_pa = max(0.0, float(r_item.balancing_dp_pa))
                if bal_pa >= 3000.0:
                    return True
                base_kpa = max(0.0, float(r_item.loop_dp_kpa))
                tot_kpa = base_kpa + bal_pa / 1000.0
                return tot_kpa > 1e-6 and (bal_pa / 1000.0) / tot_kpa >= 0.25

            has_active_bal_valves = any(_is_effective_balancing_valve(r) for r in model.risers)
            default_max_imb = 0.25 if has_active_bal_valves else 0.15
            try:
                raw_imb_cfg = model.parameters.get("max_loop_imbalance_ratio")
                max_imb = float(raw_imb_cfg) if raw_imb_cfg is not None else default_max_imb
            except (TypeError, ValueError):
                max_imb = default_max_imb
            if imb_ratio > max_imb + 1e-6:
                issues_out.append(
                    {
                        "code": "HVAC_LOOP_HYDRAULIC_IMBALANCE",
                        "severity": "error",
                        "imbalance_pct": round(imb_ratio * 100.0, 2),
                        "max_allowable_pct": round(max_imb * 100.0, 2),
                        "loop_dps_kpa": {rid: round(v, 3) for rid, v in eff_dps},
                        "message": (
                            f"并联立管环路总阻力不平衡率 {imb_ratio * 100.0:.1f}% 超出 GB 50736 允许上限 "
                            f"{max_imb * 100.0:.0f}%（最大 {max_dp:.2f} kPa vs 最小 {min_dp:.2f} kPa）"
                        ),
                    }
                )

    return issues_out, unverified_segments


def check_model_hydraulic_limits(model: "HeatingNetworkModel") -> list[dict[str, Any]]:
    """Verify pipe `DN`, active positive flows, nodal flow balance, riser taper, and GB 50736 velocity & friction caps."""
    issues_out, _ = audit_model_pipe_hydraulics_and_balance(model)
    return issues_out


@dataclass(frozen=True, slots=True)
class RadiatorGroupNode:
    """One physical radiator assembly (or paired series assemblies) served by a riser on a floor."""

    node_id: str
    floor: int
    room_id: str
    room_name: str
    riser_id: str
    model: str
    total_sections: int
    group_sections: tuple[int, ...]
    x_mm: float  # relative to building_origin_mm[0]
    y_mm: float  # relative to building_origin_mm[1]
    z_floor_m: float
    orientation: Literal["horizontal", "vertical"] = "horizontal"
    is_corridor: bool = False
    branch_dn: str = "DN15"
    has_trv: bool = True
    has_lockshield: bool = True
    has_manual_air_vent: bool = True


@dataclass(frozen=True, slots=True)
class RiserGroupNode:
    """One vertical supply + return double-pipe riser pair (`L1`..`Ln`)."""

    riser_id: str
    position_label: str
    room_range: str
    side: Literal["north", "south", "west_end", "east_end"]
    bay_index: int  # 0..N-1 along X
    x_mm: float  # midpoint relative to building_origin_mm[0]
    y_mm: float  # midpoint relative to building_origin_mm[1]
    supply_offset_dx_mm: float
    return_offset_dx_mm: float
    floors_served: tuple[int, ...]
    heat_load_w: int
    flow_kg_h: int
    total_room_sections: int
    sections_by_floor: dict[str, int]
    diameters_by_segment: dict[str, str]  # e.g. "5F_to_4F": "DN20"
    loop_dp_kpa: float
    balancing_dp_pa: int
    balancing_valve_dn: str = "DN20"
    has_top_air_vent: bool = True
    has_bottom_drain: bool = True


@dataclass(frozen=True, slots=True)
class PipeSegmentEdge:
    """Directed 3D pipe segment in the unified heating network."""

    segment_id: str
    role: Literal[
        "entrance_supply_riser",
        "supply_main",
        "return_main",
        "total_return_main",
        "riser_supply",
        "riser_return",
        "branch_supply",
        "branch_return",
        "expansion_pipe",
    ]
    dn: str
    start_xyz_mm: tuple[float, float, float]
    end_xyz_mm: tuple[float, float, float]
    nominal_length_m: float
    flow_kg_h: int
    slope: float = 0.003
    slope_direction: str = "east"
    from_node: str = ""
    to_node: str = ""
    floor_visibility: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class SpecialtyDeviceNode:
    """Valves, compensators, anchors, air vents, drains, pumps, expansion tank, or entrance unit."""

    device_id: str
    kind: Literal[
        "thermal_entrance",
        "circulating_pump",
        "expansion_tank",
        "square_compensator",
        "fixed_anchor",
        "air_vent",
        "drain_valve",
        "balancing_valve",
        "gate_valve",
    ]
    name_zh: str
    spec: str
    quantity: int
    floor: int
    xyz_mm: tuple[float, float, float]
    host_segment_id: str = ""


@dataclass(frozen=True, slots=True)
class ScheduleEntry:
    seq: int
    category: str
    name: str
    spec: str
    unit: str
    quantity: str
    remark: str


@dataclass(slots=True)
class HeatingNetworkModel:
    """Complete single-source-of-truth HVAC heating model."""

    schema: str
    project_name: str
    organization: str
    advisors: str
    design_standard: str
    parameters: dict[str, Any]
    building_grid: dict[str, Any]
    risers: list[RiserGroupNode] = field(default_factory=list)
    radiators: list[RadiatorGroupNode] = field(default_factory=list)
    pipe_segments: list[PipeSegmentEdge] = field(default_factory=list)
    devices: list[SpecialtyDeviceNode] = field(default_factory=list)
    schedule_entries: list[ScheduleEntry] = field(default_factory=list)
    design_notes: list[str] = field(default_factory=list)
    discrepancy_notes: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def save_json(self, path: Path) -> Path:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        return out

    # ------------------------------------------------------------------
    # Dynamic model-derived metadata helpers (zero project hardcoding)
    # ------------------------------------------------------------------
    def inferred_floors(self) -> list[int]:
        """Return sorted building floor numbers derived from radiators, risers, or building_grid."""
        flrs = {int(rad.floor) for rad in self.radiators} | {
            int(f) for r in self.risers for f in r.floors_served
        }
        if not flrs:
            for k in (self.building_grid.get("floors") or {}):
                m = re.fullmatch(r"(\d+)F", str(k).strip(), flags=re.IGNORECASE)
                if m:
                    flrs.add(int(m.group(1)))
        return sorted(flrs) if flrs else [1]

    def inferred_floor_elevations_m(self) -> tuple[list[tuple[int, float]], float, float]:
        """Return `(sorted [(floor_int, z_m), ...], story_height_m, roof_elevation_m)` from model data."""
        floors = self.inferred_floors()
        known_z: dict[int, float] = {}
        for fl in floors:
            zs = [float(rad.z_floor_m) for rad in self.radiators if rad.floor == fl]
            if zs:
                known_z[fl] = round(min(zs), 3)

        explicit_sh = self.parameters.get("story_height_m")
        if explicit_sh is not None and float(explicit_sh) > 0:
            story_h = float(explicit_sh)
        elif len(known_z) >= 2:
            k_sorted = sorted(known_z)
            diffs = [
                (known_z[k_sorted[i + 1]] - known_z[k_sorted[i]]) / max(1, k_sorted[i + 1] - k_sorted[i])
                for i in range(len(k_sorted) - 1)
                if known_z[k_sorted[i + 1]] > known_z[k_sorted[i]]
            ]
            story_h = round(float(median(diffs)), 3) if diffs else 3.3
        else:
            story_h = 3.3

        base_fl = floors[0]
        base_z = known_z.get(base_fl, 0.0)
        elev_list: list[tuple[int, float]] = []
        for fl in floors:
            z_val = known_z.get(fl, round(base_z + (fl - base_fl) * story_h, 3))
            elev_list.append((fl, z_val))

        max_fl_z = elev_list[-1][1] if elev_list else 0.0
        explicit_roof = self.parameters.get("roof_elevation_m")
        roof_z = round(float(explicit_roof) if explicit_roof is not None else (max_fl_z + story_h), 3)
        return elev_list, story_h, roof_z

    def riser_span_label(self) -> str:
        """Return concise riser range label such as `L1～L16` or `L1～L2`."""
        if not self.risers:
            return ""
        if len(self.risers) == 1:
            return self.risers[0].riser_id
        return f"{self.risers[0].riser_id}～{self.risers[-1].riser_id}"

    def inferred_entrance_supply_dn(self) -> str:
        """Infer main entrance supply riser nominal diameter from `parameters` or `pipe_segments`."""
        explicit = str(self.parameters.get("entrance_supply_dn") or "").strip()
        if explicit:
            return explicit
        for seg in self.pipe_segments:
            if seg.role == "entrance_supply_riser" and seg.dn:
                return seg.dn
        for seg in self.pipe_segments:
            if seg.role == "supply_main" and seg.from_node == "THERMAL_ENTRANCE" and seg.dn:
                return seg.dn
        for seg in self.pipe_segments:
            if seg.role == "supply_main" and seg.dn:
                return seg.dn
        return "DN50"

    def inferred_pipe_dns_by_role(self, *roles: str) -> list[str]:
        """Return sorted unique `DN*` values across matching `pipe_segments`."""
        role_set = set(roles)
        return sorted({seg.dn for seg in self.pipe_segments if seg.role in role_set and seg.dn})

    def inferred_branch_dns(self) -> list[str]:
        """Return sorted unique radiator branch nominal diameters from `pipe_segments` or `radiators`."""
        seg_dns = self.inferred_pipe_dns_by_role("branch_supply", "branch_return")
        if seg_dns:
            return seg_dns
        rad_dns = sorted({rad.branch_dn for rad in self.radiators if rad.branch_dn})
        return rad_dns or ["DN15"]

    def inferred_riser_dns(self) -> list[str]:
        """Return sorted unique vertical riser nominal diameters from `pipe_segments` or `risers`."""
        seg_dns = self.inferred_pipe_dns_by_role("riser_supply", "riser_return")
        if seg_dns:
            return seg_dns
        r_dns = sorted({dn for r in self.risers for dn in r.diameters_by_segment.values() if dn})
        return r_dns

    def find_device(self, kind: str) -> SpecialtyDeviceNode | None:
        for dev in self.devices:
            if dev.kind == kind:
                return dev
        return None

    def find_main_air_vent(self) -> SpecialtyDeviceNode | None:
        for dev in self.devices:
            if dev.kind == "air_vent" and not dev.host_segment_id.endswith("-SUPP"):
                return dev
        return self.find_device("air_vent")

    def format_expansion_tank_labels(self) -> tuple[str, str, float | None]:
        """Return `(title_label, detail_label, z_bottom_m)` derived from `expansion_tank` device or parameters."""
        dev = self.find_device("expansion_tank")
        if dev is not None:
            z_m = round(float(dev.xyz_mm[2]) / 1000.0, 3)
            spec_s = dev.spec.strip()
            if "(" in spec_s and spec_s.endswith(")"):
                head, tail = spec_s.split("(", 1)
                head_clean = head.replace("有效容积", "").strip()
                title = f"{dev.name_zh} {head_clean}".strip() if head_clean else dev.name_zh
                detail = f"({tail}"
            else:
                title = f"{dev.name_zh} {spec_s}".strip()
                detail = f"(底标高{z_m:+.3f}m)"
            return title, detail, z_m
        lbl = str(self.parameters.get("expansion_tank_label") or "系统高位定压装置")
        dtl = str(self.parameters.get("expansion_tank_detail") or "(详系统设计说明)")
        return lbl, dtl, None

    def effective_heat_load_kw(self) -> float:
        """Return total system heat load $Q$ in kW from `parameters` or summed riser loads."""
        raw_q = self.parameters.get("total_heat_load_kw")
        if raw_q is not None:
            try:
                q_val = float(raw_q)
                if math.isfinite(q_val) and q_val > 0.0:
                    return q_val
            except (TypeError, ValueError):
                pass
        sum_w = sum(float(r.heat_load_w) for r in self.risers if r.heat_load_w > 0)
        return round(sum_w / 1000.0, 3) if sum_w > 0.0 else 0.0

    def computed_thermal_flow_kg_h(self) -> float:
        """Compute canonical thermal balance mass flow $G = \\frac{3600 \\cdot Q_{\\text{kW}}}{4.187 \\cdot (t_g - t_h)}$ (kg/h)."""
        try:
            tg = float(self.parameters.get("supply_temp_c", 75.0))
            th = float(self.parameters.get("return_temp_c", 50.0))
        except (TypeError, ValueError):
            return 0.0
        dt = tg - th
        q_kw = self.effective_heat_load_kw()
        if math.isfinite(dt) and dt > 0.0 and q_kw > 0.0:
            return (3600.0 * q_kw) / (4.187 * dt)
        return 0.0

    def effective_design_flow_kg_h(self) -> int:
        """Return thermally balanced design flow $G$ (kg/h), preferring $G = \\frac{3600 Q}{4.187 \\Delta t}$ when $Q, \\Delta t > 0$."""
        g_calc = self.computed_thermal_flow_kg_h()
        if g_calc > 0.0:
            return int(round(g_calc))
        raw_g = self.parameters.get("design_flow_kg_h")
        if raw_g is not None:
            try:
                gv = float(raw_g)
                if math.isfinite(gv) and gv > 0.0:
                    return int(round(gv))
            except (TypeError, ValueError):
                pass
        sum_r_flow = sum(int(r.flow_kg_h) for r in self.risers if r.flow_kg_h > 0)
        return sum_r_flow if sum_r_flow > 0 else 0

    def format_pump_dynamic_spec(self) -> str:
        """Format pump flow/head dynamically from `circulating_pump` device or $G = \\frac{3600 Q}{4.187 \\Delta t}$."""
        pump_dev = self.find_device("circulating_pump")
        if pump_dev is not None and pump_dev.spec.strip():
            return pump_dev.spec.strip()
        g_kgh = self.effective_design_flow_kg_h()
        dp_kpa = 0.0
        try:
            dp_kpa = float(self.parameters.get("most_unfavorable_dp_kpa") or 0.0)
        except (TypeError, ValueError):
            dp_kpa = 0.0
        if g_kgh > 0:
            q_m3h = g_kgh / 1000.0
            head_part = f", H={round((dp_kpa / 9.81) * 1.15, 1):g}m" if dp_kpa > 0 else ""
            return f"G={g_kgh}kg/h (Q={q_m3h:.2f}m³/h{head_part})"
        return "循环动力装置"

    def format_thermal_entrance_labels(self) -> tuple[str, str]:
        """Return `(entrance_label, pump_label)` for floor-plan callouts derived from `devices` & $G = \\frac{3600 Q}{4.187 \\Delta t}$."""
        tg = float(self.parameters.get("supply_temp_c", 75.0))
        th = float(self.parameters.get("return_temp_c", 50.0))
        g_kgh = self.effective_design_flow_kg_h()
        ent_dev = self.find_device("thermal_entrance")
        if ent_dev is not None:
            ent_lbl = f"{ent_dev.name_zh}({ent_dev.spec})" if ent_dev.spec else f"{ent_dev.name_zh}({tg:g}/{th:g}℃)"
        else:
            ent_lbl = str(
                self.parameters.get("thermal_entrance_label")
                or (f"热力入口装置({tg:g}/{th:g}℃, G={g_kgh}kg/h)" if g_kgh > 0 else f"热力入口装置({tg:g}/{th:g}℃)")
            )

        pump_dev = self.find_device("circulating_pump")
        if pump_dev is not None:
            qty_s = f"{pump_dev.quantity}台" if pump_dev.quantity > 0 else ""
            p_spec = self.format_pump_dynamic_spec()
            pump_lbl = f"{pump_dev.name_zh}{qty_s}({p_spec})" if p_spec else f"{pump_dev.name_zh}{qty_s}"
        elif self.parameters.get("pump_label"):
            pump_lbl = str(self.parameters["pump_label"])
        else:
            pump_lbl = f"设计循环流量 G={g_kgh}kg/h (Q={g_kgh / 1000.0:.2f}m³/h)" if g_kgh > 0 else "热力入口接外网供回水干管"
        return ent_lbl, pump_lbl

    def format_total_return_main_callout(self, *, for_axonometric: bool = False) -> str:
        """Format reverse-return total main callout dynamically from `total_return_main` & `return_main` edges."""
        tot_segs = [s for s in self.pipe_segments if s.role == "total_return_main"]
        retn_segs = [s for s in self.pipe_segments if s.role == "return_main"]
        th = self.parameters.get("return_temp_c", 50)
        if tot_segs:
            z_seg = tot_segs[0]
            z_id = z_seg.segment_id
            z_dn = z_seg.dn
            z_len = z_seg.nominal_length_m
            z_slp = z_seg.slope
            z_elev = z_seg.start_xyz_mm[2] / 1000.0
        else:
            z_id = "Z1"
            z_dn = retn_segs[-1].dn if retn_segs else self.inferred_entrance_supply_dn()
            b_len = float(self.building_grid.get("building_length_mm", 0.0))
            z_len = round(b_len / 1000.0, 1) if b_len > 0 else 0.0
            z_slp = retn_segs[0].slope if retn_segs else 0.003
            z_elev = (retn_segs[0].start_xyz_mm[2] / 1000.0) if retn_segs else -0.65

        len_part = f"L={z_len:g}m, " if z_len > 0 else ""
        if not for_axonometric:
            return f"总回水管 {z_id}: {z_dn} ({len_part}i={z_slp:g} 同程折返, 标高{z_elev:+.3f})"

        retn_span = (
            f"{retn_segs[0].segment_id}～{retn_segs[-1].segment_id}"
            if len(retn_segs) >= 2
            else (retn_segs[0].segment_id if retn_segs else "回水干管")
        )
        retn_elev = (retn_segs[0].start_xyz_mm[2] / 1000.0) if retn_segs else z_elev
        return (
            f"同程折返总回水管 {z_id}: {z_dn}, {len_part}{th:g}℃ "
            f"(标高{z_elev:+.3f}, i={z_slp:g} 坡向入口；回水干管{retn_span}标高{retn_elev:+.3f})"
        )

    @classmethod
    def load_json(cls, path: Path) -> "HeatingNetworkModel":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(raw)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "HeatingNetworkModel":
        return cls(
            schema=str(raw["schema"]),
            project_name=str(raw["project_name"]),
            organization=str(raw["organization"]),
            advisors=str(raw.get("advisors", "")),
            design_standard=str(raw.get("design_standard", "GB/T 50114-2010")),
            parameters=dict(raw["parameters"]),
            building_grid=dict(raw["building_grid"]),
            risers=[
                RiserGroupNode(
                    riser_id=r["riser_id"],
                    position_label=r["position_label"],
                    room_range=r["room_range"],
                    side=r["side"],
                    bay_index=int(r["bay_index"]),
                    x_mm=float(r["x_mm"]),
                    y_mm=float(r["y_mm"]),
                    supply_offset_dx_mm=float(r["supply_offset_dx_mm"]),
                    return_offset_dx_mm=float(r["return_offset_dx_mm"]),
                    floors_served=tuple(int(v) for v in r["floors_served"]),
                    heat_load_w=int(r["heat_load_w"]),
                    flow_kg_h=int(r["flow_kg_h"]),
                    total_room_sections=int(r["total_room_sections"]),
                    sections_by_floor={str(k): int(v) for k, v in r["sections_by_floor"].items()},
                    diameters_by_segment={str(k): str(v) for k, v in r["diameters_by_segment"].items()},
                    loop_dp_kpa=float(r["loop_dp_kpa"]),
                    balancing_dp_pa=int(r["balancing_dp_pa"]),
                    balancing_valve_dn=str(r.get("balancing_valve_dn", "DN20")),
                    has_top_air_vent=bool(r.get("has_top_air_vent", True)),
                    has_bottom_drain=bool(r.get("has_bottom_drain", True)),
                )
                for r in raw.get("risers", [])
            ],
            radiators=[
                RadiatorGroupNode(
                    node_id=rad["node_id"],
                    floor=int(rad["floor"]),
                    room_id=str(rad["room_id"]),
                    room_name=str(rad["room_name"]),
                    riser_id=str(rad["riser_id"]),
                    model=str(rad["model"]),
                    total_sections=int(rad["total_sections"]),
                    group_sections=tuple(int(g) for g in rad["group_sections"]),
                    x_mm=float(rad["x_mm"]),
                    y_mm=float(rad["y_mm"]),
                    z_floor_m=float(rad["z_floor_m"]),
                    orientation=rad.get("orientation", "horizontal"),
                    is_corridor=bool(rad.get("is_corridor", False)),
                    branch_dn=str(rad.get("branch_dn", "DN15")),
                    has_trv=bool(rad.get("has_trv", True)),
                    has_lockshield=bool(rad.get("has_lockshield", True)),
                    has_manual_air_vent=bool(rad.get("has_manual_air_vent", True)),
                )
                for rad in raw.get("radiators", [])
            ],
            pipe_segments=[
                PipeSegmentEdge(
                    segment_id=seg["segment_id"],
                    role=seg["role"],
                    dn=str(seg["dn"]),
                    start_xyz_mm=tuple(float(v) for v in seg["start_xyz_mm"]),
                    end_xyz_mm=tuple(float(v) for v in seg["end_xyz_mm"]),
                    nominal_length_m=float(seg["nominal_length_m"]),
                    flow_kg_h=int(seg["flow_kg_h"]),
                    slope=float(seg.get("slope", 0.003)),
                    slope_direction=str(seg.get("slope_direction", "east")),
                    from_node=str(seg.get("from_node", "")),
                    to_node=str(seg.get("to_node", "")),
                    floor_visibility=tuple(int(v) for v in seg.get("floor_visibility", ())),
                )
                for seg in raw.get("pipe_segments", [])
            ],
            devices=[
                SpecialtyDeviceNode(
                    device_id=dev["device_id"],
                    kind=dev["kind"],
                    name_zh=str(dev["name_zh"]),
                    spec=str(dev["spec"]),
                    quantity=int(dev["quantity"]),
                    floor=int(dev["floor"]),
                    xyz_mm=tuple(float(v) for v in dev["xyz_mm"]),
                    host_segment_id=str(dev.get("host_segment_id", "")),
                )
                for dev in raw.get("devices", [])
            ],
            schedule_entries=[ScheduleEntry(**entry) for entry in raw.get("schedule_entries", [])],
            design_notes=list(raw.get("design_notes", [])),
            discrepancy_notes=list(raw.get("discrepancy_notes", [])),
        )


def validate_heating_network_model(model: HeatingNetworkModel) -> dict[str, Any]:
    """Verify topological completeness, conservation of radiator sections/groups, and loop integrity."""
    issues: list[dict[str, Any]] = []
    riser_ids = {r.riser_id for r in model.risers if r.riser_id}
    radiator_ids = {rad.node_id for rad in model.radiators if rad.node_id}

    if not riser_ids:
        issues.append({"code": "EMPTY_RISERS", "severity": "error", "message": "管网模型未包含任何立管组"})

    # 0. Enforce strict thermodynamic temperature gradient (`supply_temp_c > return_temp_c`)
    try:
        tg_val = float(model.parameters.get("supply_temp_c", 75.0))
        th_val = float(model.parameters.get("return_temp_c", 50.0))
    except (TypeError, ValueError):
        tg_val, th_val = float("nan"), float("nan")
    if not (math.isfinite(tg_val) and math.isfinite(th_val)) or tg_val <= th_val:
        issues.append(
            {
                "code": "INVALID_SUPPLY_RETURN_TEMP",
                "severity": "error",
                "supply_temp_c": tg_val,
                "return_temp_c": th_val,
                "message": f"供回水温度倒置或温差为零（供水 {tg_val}℃ <= 回水 {th_val}℃），违反热力学传热守恒",
            }
        )

    # 1. Check every radiator references a valid riser and has supply + return branch edges
    supp_branch_targets = {s.to_node for s in model.pipe_segments if s.role == "branch_supply" and s.to_node}
    retn_branch_sources = {s.from_node for s in model.pipe_segments if s.role == "branch_return" and s.from_node}

    for rad in model.radiators:
        if rad.riser_id not in riser_ids:
            issues.append(
                {
                    "code": "ORPHAN_RADIATOR_RISER",
                    "severity": "error",
                    "message": f"散热器 {rad.node_id} 引用了不存在的立管 {rad.riser_id}",
                }
            )
        if sum(rad.group_sections) != rad.total_sections:
            issues.append(
                {
                    "code": "RADIATOR_GROUP_SUM_MISMATCH",
                    "severity": "error",
                    "message": f"散热器 {rad.node_id} 分组片数之和 {sum(rad.group_sections)} != 总片数 {rad.total_sections}",
                }
            )
        if rad.node_id not in supp_branch_targets or rad.node_id not in retn_branch_sources:
            issues.append(
                {
                    "code": "RADIATOR_MISSING_BRANCH_PIPE",
                    "severity": "error",
                    "message": f"散热器 {rad.node_id} 缺少供水或回水连接支管",
                }
            )

    # 2. Check no direct short-circuit edge between supply and return networks without a radiator
    #    (ignore empty "" node names; include non-radiator branch_supply.to_node / branch_return.from_node!)
    supply_nodes = (
        {s.from_node for s in model.pipe_segments if "supply" in s.role and s.from_node}
        | {
            s.to_node
            for s in model.pipe_segments
            if s.role in {"supply_main", "riser_supply", "entrance_supply_riser"} and s.to_node
        }
        | {
            s.to_node
            for s in model.pipe_segments
            if s.role == "branch_supply" and s.to_node and s.to_node not in radiator_ids
        }
    )
    return_nodes = (
        {s.to_node for s in model.pipe_segments if "return" in s.role and s.to_node}
        | {
            s.from_node
            for s in model.pipe_segments
            if s.role in {"return_main", "total_return_main", "riser_return"} and s.from_node
        }
        | {
            s.from_node
            for s in model.pipe_segments
            if s.role == "branch_return" and s.from_node and s.from_node not in radiator_ids
        }
    )
    short_nodes = (supply_nodes & return_nodes) - {"THERMAL_ENTRANCE", ""}
    if short_nodes:
        issues.append(
            {
                "code": "SUPPLY_RETURN_SHORT_CIRCUIT",
                "severity": "error",
                "message": f"检测到供回水管网在非末端节点直接短接：{sorted(short_nodes)}",
            }
        )

    # 3. Check section & group totals against declared parameters
    calc_total_sections = sum(rad.total_sections for rad in model.radiators)
    calc_total_groups = sum(len(rad.group_sections) for rad in model.radiators)
    expected_sections = int(model.parameters.get("total_radiator_sections", calc_total_sections))
    expected_groups = int(model.parameters.get("total_radiator_groups", calc_total_groups))
    if calc_total_sections != expected_sections:
        issues.append(
            {
                "code": "TOTAL_SECTIONS_MISMATCH",
                "severity": "error",
                "message": f"模型散热器总片数 ({calc_total_sections}) 与设计目标 ({expected_sections}) 不一致",
            }
        )
    if calc_total_groups != expected_groups:
        issues.append(
            {
                "code": "TOTAL_GROUPS_MISMATCH",
                "severity": "error",
                "message": f"模型散热器总组数 ({calc_total_groups}) 与设计目标 ({expected_groups}) 不一致",
            }
        )

    # 4. Check supply main, return main, and reverse-return (`同程式`) vs direct-return (`异程式`) topology
    roles_present = {s.role for s in model.pipe_segments}
    direct_ret = is_direct_return_model(model)
    req_roles: list[str] = ["supply_main", "return_main", "riser_supply", "riser_return"]
    if direct_ret:
        if "total_return_main" in roles_present:
            issues.append(
                {
                    "code": "DIRECT_RETURN_HAS_TOTAL_RETURN_MAIN",
                    "severity": "error",
                    "message": "管网参数声明为异程式回水，但管段拓扑中却包含同程折返总回水管 (total_return_main)",
                }
            )
    else:
        raw_arr_s = str(model.parameters.get("return_arrangement") or "").strip().lower()
        if len(model.risers) >= 2 or not model.risers or raw_arr_s in {"reverse", "reverse_return", "reverse-return"} or "同程" in raw_arr_s:
            req_roles.append("total_return_main")

    for req_role in req_roles:
        if req_role not in roles_present:
            issues.append(
                {
                    "code": "MISSING_PIPE_ROLE",
                    "severity": "error",
                    "message": f"管网缺少关键管段类别：{req_role}",
                }
            )

    # 5. Directed graph reachability from heat source (`THERMAL_ENTRANCE`) to every riser AND every individual radiator
    if (riser_ids or model.radiators) and model.pipe_segments:
        supp_roles = {"entrance_supply_riser", "supply_main", "riser_supply", "branch_supply"}
        retn_roles = {"branch_return", "riser_return", "return_main", "total_return_main"}
        supp_adj: dict[str, set[str]] = {}
        supp_in_deg: dict[str, int] = {}
        retn_rev_adj: dict[str, set[str]] = {}
        retn_out_deg: dict[str, int] = {}
        all_named_nodes: set[str] = set()

        for seg in model.pipe_segments:
            u = (seg.from_node or "").strip()
            v = (seg.to_node or "").strip()
            if not u or not v:
                continue
            all_named_nodes.add(u)
            all_named_nodes.add(v)
            if seg.role in supp_roles:
                supp_adj.setdefault(u, set()).add(v)
                supp_in_deg.setdefault(u, 0)
                supp_in_deg[v] = supp_in_deg.get(v, 0) + 1
            if seg.role in retn_roles:
                retn_rev_adj.setdefault(v, set()).add(u)
                retn_out_deg.setdefault(v, 0)
                retn_out_deg[u] = retn_out_deg.get(u, 0) + 1

        if all_named_nodes:
            if "THERMAL_ENTRANCE" in all_named_nodes:
                supp_roots = ["THERMAL_ENTRANCE"]
                retn_sinks = ["THERMAL_ENTRANCE"]
            else:
                main_supp_nodes = {
                    (s.from_node or "").strip()
                    for s in model.pipe_segments
                    if s.role in {"entrance_supply_riser", "supply_main"} and (s.from_node or "").strip()
                }
                supp_roots = sorted(n for n in main_supp_nodes if supp_in_deg.get(n, 0) == 0)
                main_retn_nodes = {
                    (s.to_node or "").strip()
                    for s in model.pipe_segments
                    if s.role in {"total_return_main", "return_main"} and (s.to_node or "").strip()
                }
                retn_sinks = sorted(n for n in main_retn_nodes if retn_out_deg.get(n, 0) == 0)

            supp_reached: set[str] = set(supp_roots)
            q_s: deque[str] = deque(supp_roots)
            while q_s:
                cur_n = q_s.popleft()
                if cur_n in radiator_ids:
                    continue
                for nxt_n in supp_adj.get(cur_n, ()):
                    if nxt_n not in supp_reached:
                        supp_reached.add(nxt_n)
                        q_s.append(nxt_n)

            retn_reached: set[str] = set(retn_sinks)
            q_r: deque[str] = deque(retn_sinks)
            while q_r:
                cur_n = q_r.popleft()
                if cur_n in radiator_ids:
                    continue
                for prev_n in retn_rev_adj.get(cur_n, ()):
                    if prev_n not in retn_reached:
                        retn_reached.add(prev_n)
                        q_r.append(prev_n)

            island_risers: list[str] = []
            for r_node in model.risers:
                rid = r_node.riser_id
                r_pat = re.compile(rf"^{re.escape(rid)}(?:$|[_-].*)", re.IGNORECASE)
                r_cands = {n for n in all_named_nodes if r_pat.match(n)} | {
                    rad.node_id for rad in model.radiators if rad.riser_id == rid and rad.node_id
                }
                s_ok = bool(r_cands & supp_reached)
                r_ok = bool(r_cands & retn_reached)
                if not (s_ok and r_ok):
                    missing_dir = "供水与回水" if (not s_ok and not r_ok) else ("供水" if not s_ok else "回水")
                    island_risers.append(f"{rid}({missing_dir}不可达)")
            if island_risers:
                issues.append(
                    {
                        "code": "UNREACHABLE_ISLAND_RISER",
                        "severity": "error",
                        "unreachable_risers": island_risers,
                        "message": f"检测到从热源出发有向拓扑不可达的孤岛立管：{', '.join(island_risers)}",
                    }
                )

            unreachable_radiators: list[str] = []
            for rad in model.radiators:
                rnid = (rad.node_id or "").strip()
                s_rad_ok = bool(rnid and rnid in supp_reached)
                r_rad_ok = bool(rnid and rnid in retn_reached)
                if not (s_rad_ok and r_rad_ok):
                    missing_dir = "供水与回水" if (not s_rad_ok and not r_rad_ok) else ("供水" if not s_rad_ok else "回水")
                    unreachable_radiators.append(f"{rnid or rad.riser_id}({missing_dir}不可达)")
            if unreachable_radiators:
                issues.append(
                    {
                        "code": "UNREACHABLE_RADIATOR",
                        "severity": "error",
                        "unreachable_radiators": unreachable_radiators,
                        "message": f"检测到与热源或回水总管断开的孤立散热器：{', '.join(unreachable_radiators)}",
                    }
                )

    # 6. Explicit pipe DN, active flow, nodal flow balance & hydraulic limit verification
    hyd_issues, unverified_segments = audit_model_pipe_hydraulics_and_balance(model)
    issues.extend(hyd_issues)

    errors = [i for i in issues if i["severity"] == "error"]
    hyd_status = "unverified" if unverified_segments else ("failed" if hyd_issues else "verified")
    return {
        "valid": len(errors) == 0,
        "riser_count": len(model.risers),
        "radiator_node_count": len(model.radiators),
        "total_radiator_groups": calc_total_groups,
        "total_radiator_sections": calc_total_sections,
        "pipe_segment_count": len(model.pipe_segments),
        "device_count": len(model.devices),
        "hydraulic_verification_status": hyd_status,
        "unverified_segments": unverified_segments,
        "issues": issues,
    }


def plan_hvac_sheet_specs_for_model(model: HeatingNetworkModel) -> list[dict[str, Any]]:
    """Derive floor-plan grouping, drawing numbers, titles, and filenames dynamically from `model` floors.

    - 1-story (`[1]`): `暖施-01_首层供暖平面图.dxf`, `暖施-02_供暖系统轴测图.dxf`, `暖施-03_设计说明及设备材料表.dxf`
    - 2-story (`[1, 2]`): `暖施-01_首层供暖平面图.dxf`, `暖施-02_二层供暖平面图.dxf`, `暖施-03_供暖系统轴测图.dxf`, `暖施-04_设计说明及设备材料表.dxf`
    - 5-story (`[1..5]`): `暖施-01_首层供暖平面图.dxf`, `暖施-02_二至四层供暖平面图.dxf`, `暖施-03_五层供暖平面图.dxf`, `暖施-04_供暖系统轴测图.dxf`, `暖施-05_设计说明及设备材料表.dxf`
    - Arbitrary `N`-story: groups consecutive intermediate floors only when their radiator layouts match.
    """
    floors = model.inferred_floors()
    specs: list[dict[str, Any]] = []
    seq_no = 1

    def _rad_layout_sig(fl_no: int) -> tuple[tuple[int, int, int, tuple[int, ...], bool], ...]:
        return tuple(
            sorted(
                (
                    int(round(r.x_mm / 10.0)),
                    int(round(r.y_mm / 10.0)),
                    int(r.total_sections),
                    tuple(int(g) for g in r.group_sections),
                    bool(r.is_corridor),
                )
                for r in model.radiators
                if int(r.floor) == fl_no
            )
        )

    plan_groups: list[tuple[str, Literal["ground_1f", "standard_2_4f", "top_5f"], tuple[int, ...]]] = []
    if len(floors) == 1:
        f0 = floors[0]
        plan_groups.append((f"plan_{f0}f" if f0 != 1 else "plan_1f", "ground_1f", (f0,)))
    elif len(floors) == 2:
        f_lo, f_hi = floors[0], floors[1]
        k_lo = "plan_1f" if f_lo == 1 else f"plan_{f_lo}f"
        k_hi = f"plan_{f_hi}f"
        plan_groups.append((k_lo, "ground_1f", (f_lo,)))
        plan_groups.append((k_hi, "top_5f", (f_hi,)))
    else:
        f_lo, f_hi = floors[0], floors[-1]
        k_lo = "plan_1f" if f_lo == 1 else f"plan_{f_lo}f"
        plan_groups.append((k_lo, "ground_1f", (f_lo,)))

        mid_floors = floors[1:-1]
        grouped_mids: list[list[int]] = []
        for mf in mid_floors:
            if (
                grouped_mids
                and mf == grouped_mids[-1][-1] + 1
                and _rad_layout_sig(mf) == _rad_layout_sig(grouped_mids[-1][-1])
            ):
                grouped_mids[-1].append(mf)
            else:
                grouped_mids.append([mf])

        for mg in grouped_mids:
            if len(mg) == 1:
                mk = f"plan_{mg[0]}f"
            elif mg[0] == 2 and mg[-1] == 4:
                mk = "plan_2_4f"
            else:
                mk = f"plan_{mg[0]}_{mg[-1]}f"
            plan_groups.append((mk, "standard_2_4f", tuple(mg)))

        k_hi = "plan_5f" if f_hi == 5 else f"plan_{f_hi}f"
        plan_groups.append((k_hi, "top_5f", (f_hi,)))

    for sheet_key, plan_mode, fl_tuple in plan_groups:
        dwg_no = f"暖施-{seq_no:02d}"
        title = format_floor_span_plan_title_zh(fl_tuple)
        specs.append(
            {
                "sheet_key": sheet_key,
                "drawing_no": dwg_no,
                "sheet_title": title,
                "filename": f"{dwg_no}_{title}.dxf",
                "plan_mode": plan_mode,
                "floors": fl_tuple,
                "is_plan": True,
            }
        )
        seq_no += 1

    ax_no = f"暖施-{seq_no:02d}"
    specs.append(
        {
            "sheet_key": "axonometric",
            "drawing_no": ax_no,
            "sheet_title": "供暖系统轴测图",
            "filename": f"{ax_no}_供暖系统轴测图.dxf",
            "plan_mode": "axonometric",
            "floors": tuple(floors),
            "is_plan": False,
        }
    )
    seq_no += 1

    ns_no = f"暖施-{seq_no:02d}"
    specs.append(
        {
            "sheet_key": "notes_schedule",
            "drawing_no": ns_no,
            "sheet_title": "供暖设计施工说明及设备材料表",
            "filename": f"{ns_no}_设计说明及设备材料表.dxf",
            "plan_mode": "notes_schedule",
            "floors": tuple(floors),
            "is_plan": False,
        }
    )
    return specs


def _select_economic_hvac_dn(
    flow_kg_h: float,
    *,
    is_main: bool,
    econ_rm_lo: float = 60.0,
    rm_cap_pa_m: float = 120.0,
    min_nominal_mm: int = 15,
) -> tuple[str, dict[str, Any]]:
    """Select optimal GB 50736 standard `DN` targeting economic specific friction `[econ_rm_lo, rm_cap_pa_m]`."""
    g_pos = max(0.0, float(flow_kg_h)) if math.isfinite(float(flow_kg_h)) else 0.0
    if g_pos <= 1e-6:
        for dn_s, _d_mm, _vm, _vr in HVAC_STEEL_PIPE_TABLE:
            nom = _parse_nominal_dn_mm(dn_s) or 15
            if nom >= min_nominal_mm:
                hyd0 = evaluate_hvac_pipe_hydraulics(dn_s, 0.0, is_main=is_main, max_specific_friction_pa_m=rm_cap_pa_m)
                assert hyd0 is not None
                return dn_s, hyd0

    target_rm = 0.5 * (econ_rm_lo + rm_cap_pa_m)
    compliant_in_band: list[tuple[float, int, str, dict[str, Any]]] = []
    compliant_below_band: list[tuple[float, int, str, dict[str, Any]]] = []
    fallback_largest: tuple[str, dict[str, Any]] | None = None

    for dn_s, _d_mm, _vm, _vr in HVAC_STEEL_PIPE_TABLE:
        nom = _parse_nominal_dn_mm(dn_s) or 15
        if nom < min_nominal_mm:
            continue
        hyd = evaluate_hvac_pipe_hydraulics(dn_s, g_pos, is_main=is_main, max_specific_friction_pa_m=rm_cap_pa_m)
        assert hyd is not None
        fallback_largest = (dn_s, hyd)
        if hyd["within_limits"]:
            rm = float(hyd["specific_friction_pa_m"])
            if econ_rm_lo <= rm <= rm_cap_pa_m + 0.05:
                compliant_in_band.append((abs(rm - target_rm), nom, dn_s, hyd))
            else:
                compliant_below_band.append((econ_rm_lo - rm, nom, dn_s, hyd))

    if compliant_in_band:
        compliant_in_band.sort(key=lambda item: (item[0], item[1]))
        _, _, best_dn, best_hyd = compliant_in_band[0]
        return best_dn, best_hyd
    if compliant_below_band:
        compliant_below_band.sort(key=lambda item: (item[1], item[0]))
        _, _, best_dn, best_hyd = compliant_below_band[0]
        return best_dn, best_hyd
    assert fallback_largest is not None
    return fallback_largest


def auto_size_hvac_hydraulics(
    model: HeatingNetworkModel,
    *,
    econ_rm_range_pa_m: tuple[float, float] = (60.0, 120.0),
    target_valve_authority: float = 0.30,
    max_imbalance_pct: float = 5.0,
    local_loss_ratio: float = 0.35,
    terminal_allowance_kpa: float = 8.0,
) -> dict[str, Any]:
    """Directed-graph GB 50736 hydraulic auto-sizer & static balancing valve `Kv`/authority optimizer.

    - Selects optimal standard nominal diameters `DN` across all main/riser/branch segments within
      economic specific friction (`60-120 Pa/m` by default) and GB 50736 velocity limits, enforcing
      monotonic riser tapering;
    - Computes directed-graph supply + riser + return loop resistances from `THERMAL_ENTRANCE`;
    - Sizes static balancing valves (`balancing_valve_dn`, `balancing_dp_pa`, `kv_setting`) with
      valve authority `S >= target_valve_authority` (`0.30`) so parallel loop imbalance converges `< 5%`.
    """
    econ_lo = float(econ_rm_range_pa_m[0])
    econ_hi = float(econ_rm_range_pa_m[1])
    if not (math.isfinite(econ_lo) and math.isfinite(econ_hi) and 10.0 <= econ_lo <= econ_hi <= 300.0):
        raise ValueError(f"econ_rm_range_pa_m must satisfy 10 <= lo <= hi <= 300, got {econ_rm_range_pa_m}")
    if not (math.isfinite(target_valve_authority) and 0.05 <= target_valve_authority <= 0.80):
        raise ValueError(f"target_valve_authority must be in [0.05, 0.80], got {target_valve_authority}")

    # Measure pre-optimization loop hydraulic imbalance
    pre_dps = [
        float(r.loop_dp_kpa) + max(0.0, float(r.balancing_dp_pa)) / 1000.0
        for r in model.risers
        if math.isfinite(float(r.loop_dp_kpa)) and float(r.loop_dp_kpa) > 0.0
    ]
    before_imb_ratio = (
        (max(pre_dps) - min(pre_dps)) / max(1e-6, max(pre_dps)) if len(pre_dps) >= 2 else 0.0
    )

    new_params = dict(model.parameters)
    new_params.pop("hydraulic_exceedances", None)
    new_params.pop("hydraulic_sizing_exceeded", None)
    raw_main_cap = new_params.get("max_specific_friction_pa_m")
    if raw_main_cap is not None:
        try:
            parsed_main_cap = float(raw_main_cap)
            if math.isfinite(parsed_main_cap) and parsed_main_cap > 0.0:
                eff_main_rm_cap = min(econ_hi, parsed_main_cap)
                new_params["max_specific_friction_pa_m"] = eff_main_rm_cap
            else:
                eff_main_rm_cap = econ_hi
                new_params["max_specific_friction_pa_m"] = econ_hi
        except (TypeError, ValueError):
            eff_main_rm_cap = econ_hi
            new_params["max_specific_friction_pa_m"] = econ_hi
    else:
        eff_main_rm_cap = econ_hi
        new_params["max_specific_friction_pa_m"] = econ_hi

    raw_riser_cap = new_params.get("max_riser_specific_friction_pa_m")
    if raw_riser_cap is not None:
        try:
            parsed_riser_cap = float(raw_riser_cap)
            if math.isfinite(parsed_riser_cap) and parsed_riser_cap > 0.0:
                eff_riser_rm_cap = parsed_riser_cap
            else:
                eff_riser_rm_cap = max(eff_main_rm_cap, econ_hi)
        except (TypeError, ValueError):
            eff_riser_rm_cap = max(eff_main_rm_cap, econ_hi)
    else:
        eff_riser_rm_cap = max(eff_main_rm_cap, econ_hi)
    new_params["max_riser_specific_friction_pa_m"] = eff_riser_rm_cap

    main_roles = {"entrance_supply_riser", "supply_main", "return_main", "total_return_main"}
    pipe_sizing_schedule: list[dict[str, Any]] = []
    sized_segments: list[PipeSegmentEdge] = []
    seg_dp_kpa_by_id: dict[str, float] = {}

    for seg in model.pipe_segments:
        is_m = seg.role in main_roles
        rm_cap = eff_main_rm_cap if is_m else eff_riser_rm_cap
        min_nom = 20 if is_m else 15
        g_flow = abs(float(seg.flow_kg_h)) if math.isfinite(float(seg.flow_kg_h)) else 0.0
        opt_dn, hyd = _select_economic_hvac_dn(
            g_flow,
            is_main=is_m,
            econ_rm_lo=min(econ_lo, 0.5 * rm_cap),
            rm_cap_pa_m=rm_cap,
            min_nominal_mm=min_nom,
        )
        len_m = max(0.0, float(seg.nominal_length_m))
        dp_seg_kpa = (float(hyd["specific_friction_pa_m"]) * len_m * (1.0 + local_loss_ratio)) / 1000.0
        seg_dp_kpa_by_id[seg.segment_id] = dp_seg_kpa
        clean_flow_int = max(0, int(round(g_flow)))
        sized_seg = replace(seg, dn=opt_dn, flow_kg_h=clean_flow_int)
        sized_segments.append(sized_seg)
        pipe_sizing_schedule.append(
            {
                "segment_id": seg.segment_id,
                "role": seg.role,
                "old_dn": seg.dn,
                "new_dn": opt_dn,
                "flow_kg_h": clean_flow_int,
                "velocity_m_s": hyd["velocity_m_s"],
                "specific_friction_pa_m": hyd["specific_friction_pa_m"],
                "segment_dp_kpa": round(dp_seg_kpa, 4),
            }
        )

    # Size radiator branch DNs proportional to each radiator's section share on its riser
    riser_by_id = {r.riser_id: r for r in model.risers}
    sized_radiators: list[RadiatorGroupNode] = []
    for rad in model.radiators:
        parent_r = riser_by_id.get(rad.riser_id)
        if parent_r is not None and parent_r.total_room_sections > 0 and parent_r.flow_kg_h > 0:
            rad_flow = float(parent_r.flow_kg_h) * (float(rad.total_sections) / float(parent_r.total_room_sections))
        else:
            rad_flow = max(40.0, float(rad.total_sections) * 6.0)
        rad_dn, _ = _select_economic_hvac_dn(
            rad_flow,
            is_main=False,
            econ_rm_lo=min(econ_lo, eff_riser_rm_cap),
            rm_cap_pa_m=eff_riser_rm_cap,
            min_nominal_mm=15,
        )
        sized_radiators.append(replace(rad, branch_dn=rad_dn))

    # Build directed graph shortest/longest path head-loss accumulator from heat source to each riser
    supp_roles = {"entrance_supply_riser", "supply_main", "riser_supply"}
    retn_roles = {"riser_return", "return_main", "total_return_main"}
    supp_adj: dict[str, list[tuple[str, float]]] = {}
    retn_rev_adj: dict[str, list[tuple[str, float]]] = {}
    supp_in_deg: dict[str, int] = {}
    retn_out_deg: dict[str, int] = {}
    named_nodes: set[str] = set()

    for seg in sized_segments:
        u = (seg.from_node or "").strip()
        v = (seg.to_node or "").strip()
        if not u or not v:
            continue
        named_nodes.add(u)
        named_nodes.add(v)
        dp_v = seg_dp_kpa_by_id.get(seg.segment_id, 0.0)
        if seg.role in supp_roles:
            supp_adj.setdefault(u, []).append((v, dp_v))
            supp_in_deg.setdefault(u, 0)
            supp_in_deg[v] = supp_in_deg.get(v, 0) + 1
        if seg.role in retn_roles:
            retn_rev_adj.setdefault(v, []).append((u, dp_v))
            retn_out_deg.setdefault(v, 0)
            retn_out_deg[u] = retn_out_deg.get(u, 0) + 1

    def _bfs_node_dp(roots: list[str], adj_map: dict[str, list[tuple[str, float]]]) -> dict[str, float]:
        dist: dict[str, float] = {rt: 0.0 for rt in roots}
        q: deque[str] = deque(roots)
        visited_hops: dict[str, int] = {rt: 0 for rt in roots}
        while q:
            cur = q.popleft()
            if visited_hops[cur] > len(named_nodes) + 2:
                continue
            for nxt, w_dp in adj_map.get(cur, ()):
                cand_dp = dist[cur] + w_dp
                if nxt not in dist or cand_dp > dist[nxt] + 1e-9:
                    dist[nxt] = cand_dp
                    visited_hops[nxt] = visited_hops[cur] + 1
                    q.append(nxt)
        return dist

    supp_roots = (
        ["THERMAL_ENTRANCE"]
        if "THERMAL_ENTRANCE" in named_nodes
        else sorted(n for n in supp_in_deg if supp_in_deg.get(n, 0) == 0)
    )
    retn_sinks = (
        ["THERMAL_ENTRANCE"]
        if "THERMAL_ENTRANCE" in named_nodes
        else sorted(n for n in retn_out_deg if retn_out_deg.get(n, 0) == 0)
    )
    supp_dp_map = _bfs_node_dp(supp_roots, supp_adj) if supp_roots else {}
    retn_dp_map = _bfs_node_dp(retn_sinks, retn_rev_adj) if retn_sinks else {}

    story_h_m = float(new_params.get("story_height_m", 3.3) or 3.3)
    interim_risers: list[tuple[RiserGroupNode, dict[str, str], str, float]] = []
    for riser in model.risers:
        seg_flows = _estimate_riser_segment_flows(model, riser)
        # Size each riser sub-segment and enforce strict flow-monotonicity (larger flow -> >= nominal DN)
        raw_sized_list: list[tuple[str, float, int, str, float]] = []
        for sk, _old_dn, sflow in seg_flows:
            dn_sub, hyd_sub = _select_economic_hvac_dn(
                sflow,
                is_main=False,
                econ_rm_lo=min(econ_lo, eff_riser_rm_cap),
                rm_cap_pa_m=eff_riser_rm_cap,
                min_nominal_mm=15,
            )
            nom_sub = _parse_nominal_dn_mm(dn_sub) or 15
            raw_sized_list.append((sk, sflow, nom_sub, dn_sub, float(hyd_sub["specific_friction_pa_m"])))

        # Enforce monotonicity sorted by ascending flow
        by_flow_idx = sorted(range(len(raw_sized_list)), key=lambda idx: raw_sized_list[idx][1])
        max_nom_so_far = 15
        fixed_diams: dict[str, str] = {}
        riser_vert_dp_kpa = 0.0
        for idx in by_flow_idx:
            sk, sflow, nom_sub, dn_sub, rm_sub = raw_sized_list[idx]
            if nom_sub < max_nom_so_far:
                nom_sub = max_nom_so_far
                dn_sub = f"DN{nom_sub}"
                hyd_adj = evaluate_hvac_pipe_hydraulics(
                    dn_sub, sflow, is_main=False, max_specific_friction_pa_m=eff_riser_rm_cap
                )
                rm_sub = float(hyd_adj["specific_friction_pa_m"]) if hyd_adj is not None else rm_sub
            else:
                max_nom_so_far = nom_sub
            fixed_diams[sk] = dn_sub
            if _INTERFLOOR_SEG_RE.fullmatch(sk):
                riser_vert_dp_kpa += (2.0 * rm_sub * story_h_m * (1.0 + local_loss_ratio)) / 1000.0

        # Preserve original segment key order
        ordered_diams = {sk: fixed_diams[sk] for sk in riser.diameters_by_segment if sk in fixed_diams}
        bv_dn, _ = _select_economic_hvac_dn(
            float(riser.flow_kg_h),
            is_main=False,
            econ_rm_lo=min(econ_lo, eff_riser_rm_cap),
            rm_cap_pa_m=eff_riser_rm_cap,
            min_nominal_mm=15,
        )

        r_pat = re.compile(rf"^{re.escape(riser.riser_id)}(?:$|[_-].*)", re.IGNORECASE)
        s_nodes = [supp_dp_map[n] for n in supp_dp_map if r_pat.match(n)]
        r_nodes = [retn_dp_map[n] for n in retn_dp_map if r_pat.match(n)]
        if s_nodes and r_nodes:
            unthrottled_kpa = max(s_nodes) + max(r_nodes) + terminal_allowance_kpa
        elif float(riser.loop_dp_kpa) > 0.0 and math.isfinite(float(riser.loop_dp_kpa)):
            unthrottled_kpa = float(riser.loop_dp_kpa)
        else:
            unthrottled_kpa = max(8.0, riser_vert_dp_kpa + terminal_allowance_kpa)

        interim_risers.append((riser, ordered_diams, bv_dn, round(unthrottled_kpa, 3)))

    # Compute target balanced loop drop so EVERY riser balancing valve achieves authority S >= target_valve_authority
    max_unthrottled_kpa = max((u_dp for _, _, _, u_dp in interim_risers), default=0.0)
    min_index_valve_kpa = max(
        3.0,
        max_unthrottled_kpa * (target_valve_authority / max(1e-6, 1.0 - target_valve_authority)),
    )
    target_total_dp_kpa = max_unthrottled_kpa + min_index_valve_kpa

    _STATIC_BAL_ORDER: tuple[tuple[str, float], ...] = (
        ("DN15", 2.5),
        ("DN20", 4.0),
        ("DN25", 8.0),
        ("DN32", 16.0),
        ("DN40", 25.0),
        ("DN50", 40.0),
        ("DN65", 63.0),
        ("DN80", 100.0),
        ("DN100", 160.0),
        ("DN125", 250.0),
        ("DN150", 400.0),
        ("DN200", 630.0),
    )
    _STATIC_BAL_KVS_BY_DN: dict[str, float] = dict(_STATIC_BAL_ORDER)

    sized_risers: list[RiserGroupNode] = []
    riser_balancing_schedule: list[dict[str, Any]] = []
    for riser, ordered_diams, bv_dn, unthrottled_kpa in interim_risers:
        bal_dp_pa = max(3000, int(round((target_total_dp_kpa - unthrottled_kpa) * 1000.0)))
        eff_total_kpa = unthrottled_kpa + bal_dp_pa / 1000.0
        authority_s = (bal_dp_pa / 1000.0) / max(1e-6, eff_total_kpa)
        q_m3_h = max(0.01, float(max(1, riser.flow_kg_h)) / 982.0)
        dp_bar = max(1e-4, (bal_dp_pa / 1000.0) / 100.0)
        kv_setting = round(q_m3_h / math.sqrt(dp_bar) * math.sqrt(982.0 / 1000.0), 3)
        base_bv_nom = _parse_nominal_dn_mm(bv_dn) or 15
        for cand_bv_dn, cand_kvs in _STATIC_BAL_ORDER:
            cand_nom = _parse_nominal_dn_mm(cand_bv_dn) or 15
            if cand_nom >= base_bv_nom and cand_kvs >= kv_setting * 1.15 - 1e-6:
                bv_dn = cand_bv_dn
                break
        else:
            bv_dn = _STATIC_BAL_ORDER[-1][0]
        kvs_nom = _STATIC_BAL_KVS_BY_DN.get(bv_dn, _STATIC_BAL_ORDER[-1][1])
        preset_turns = round(min(8.0, max(1.0, 8.0 * ((kv_setting / max(1e-4, kvs_nom)) ** 0.55))), 1)

        sized_risers.append(
            replace(
                riser,
                diameters_by_segment=ordered_diams,
                loop_dp_kpa=unthrottled_kpa,
                balancing_dp_pa=bal_dp_pa,
                balancing_valve_dn=bv_dn,
            )
        )
        riser_balancing_schedule.append(
            {
                "riser_id": riser.riser_id,
                "balancing_valve_dn": bv_dn,
                "flow_kg_h": riser.flow_kg_h,
                "unthrottled_loop_dp_kpa": unthrottled_kpa,
                "balancing_dp_pa": bal_dp_pa,
                "balanced_total_dp_kpa": round(eff_total_kpa, 3),
                "valve_authority": round(authority_s, 4),
                "kv_setting": kv_setting,
                "kvs_nominal": round(kvs_nom, 2),
                "preset_turns": preset_turns,
                "max_turns": 8.0,
            }
        )

    post_dps = [r["balanced_total_dp_kpa"] for r in riser_balancing_schedule]
    after_imb_ratio = (
        (max(post_dps) - min(post_dps)) / max(1e-6, max(post_dps)) if len(post_dps) >= 2 else 0.0
    )
    min_auth = min((r["valve_authority"] for r in riser_balancing_schedule), default=1.0)

    # Keep entrance_supply_dn & balancing_valve devices synchronized with auto-sized pipe DNs
    ent_supp_seg = next(
        (s for s in sized_segments if s.role == "entrance_supply_riser" and s.dn),
        None,
    ) or next(
        (s for s in sized_segments if s.role == "supply_main" and s.from_node == "THERMAL_ENTRANCE" and s.dn),
        None,
    ) or next((s for s in sized_segments if s.role == "supply_main" and s.dn), None)
    if ent_supp_seg is not None and "entrance_supply_dn" in new_params:
        new_params["entrance_supply_dn"] = ent_supp_seg.dn

    bal_dns_sorted = sorted({r.balancing_valve_dn for r in sized_risers if r.balancing_valve_dn})
    bal_dn_spec_str = "/".join(bal_dns_sorted) if bal_dns_sorted else "DN20"
    sized_devices = [
        replace(dev, spec=bal_dn_spec_str) if dev.kind == "balancing_valve" else dev
        for dev in model.devices
    ]

    new_params["auto_sized_hydraulics"] = True
    new_params["most_unfavorable_dp_kpa"] = round(target_total_dp_kpa, 2)
    new_params["before_imbalance_pct"] = round(before_imb_ratio * 100.0, 2)
    new_params["after_imbalance_pct"] = round(after_imb_ratio * 100.0, 4)
    new_params["min_valve_authority"] = round(min_auth, 4)
    new_params["target_valve_authority"] = round(float(target_valve_authority), 4)
    new_params["pipe_sizing_schedule"] = pipe_sizing_schedule
    new_params["riser_balancing_schedule"] = riser_balancing_schedule

    optimized_model = replace(
        model,
        parameters=new_params,
        risers=sized_risers,
        radiators=sized_radiators,
        pipe_segments=sized_segments,
        devices=sized_devices,
    )

    hyd_issues = check_model_hydraulic_limits(optimized_model)

    is_compliant = len(hyd_issues) == 0 and (after_imb_ratio * 100.0) <= max_imbalance_pct + 1e-6
    return {
        "status": "passed" if is_compliant else "failed",
        "compliant": is_compliant,
        "optimized_model": optimized_model,
        "before_imbalance_pct": round(before_imb_ratio * 100.0, 2),
        "after_imbalance_pct": round(after_imb_ratio * 100.0, 4),
        "design_pump_head_kpa": round(target_total_dp_kpa, 3),
        "min_valve_authority": round(min_auth, 4),
        "pipe_sizing_schedule": pipe_sizing_schedule,
        "riser_balancing_schedule": riser_balancing_schedule,
        "hydraulic_issues": hyd_issues,
    }


def build_hvac_load_model_from_bim_graph(
    bim_graph_or_dxf: Any,
    *,
    floors: int = 3,
    story_height_m: float = 3.3,
    indoor_temp_c: float = 18.0,
    outdoor_temp_c: float = -9.0,
    supply_temp_c: float = 75.0,
    return_temp_c: float = 50.0,
    indoor_cooling_temp_c: float = 26.0,
    outdoor_cooling_temp_c: float = 34.5,
    wall_u_w_m2k: float = 0.55,
    window_u_w_m2k: float = 2.20,
    window_to_wall_ratio: float = 0.30,
    roof_u_w_m2k: float = 0.45,
    ground_u_w_m2k: float = 0.50,
    infiltration_ach: float = 0.50,
    radiator_watt_per_section: float = 115.0,
    radiator_model: str = "TZ4-6-5",
    radiator_model_short: str = "铸铁四柱760型",
    auto_size: bool = True,
    project_name: str = "天正BIM语义图驱动采暖工程",
    organization: str = "BIM智能设计院",
    advisors: str = "",
) -> dict[str, Any]:
    """Compute room-by-room GB 50736 heating & cooling loads from `cad-bim-semantic-graph/v1` and build a validated `HeatingNetworkModel`."""
    if isinstance(bim_graph_or_dxf, dict) and "rooms" in bim_graph_or_dxf:
        graph = bim_graph_or_dxf
    else:
        from .tianzheng_graph import build_tianzheng_bim_graph

        graph = build_tianzheng_bim_graph(bim_graph_or_dxf)

    raw_rooms = [r for r in (graph.get("rooms") or []) if float(r.get("area_m2", 0.0) or 0.0) >= 1.0]
    if not raw_rooms:
        raise ValueError("BIM semantic graph contains no valid closed rooms (area_m2 >= 1.0)")

    n_floors = max(1, int(floors))
    sh_m = max(2.2, float(story_height_m))
    dt_heat = max(5.0, float(indoor_temp_c) - float(outdoor_temp_c))
    dt_cool = max(2.0, float(outdoor_cooling_temp_c) - float(indoor_cooling_temp_c))
    wwr = min(0.75, max(0.0, float(window_to_wall_ratio)))
    eff_ext_u = (1.0 - wwr) * float(wall_u_w_m2k) + wwr * float(window_u_w_m2k)

    # Derive building origin & outer bounds from graph rooms / axes / walls
    all_pts: list[tuple[float, float]] = []
    for rm in raw_rooms:
        for pt in rm.get("polygon_mm") or ():
            if len(pt) >= 2:
                all_pts.append((float(pt[0]), float(pt[1])))
    bx0 = min((p[0] for p in all_pts), default=0.0)
    by0 = min((p[1] for p in all_pts), default=0.0)
    bx1 = max((p[0] for p in all_pts), default=bx0 + 18000.0)
    by1 = max((p[1] for p in all_pts), default=by0 + 12000.0)
    b_len_mm = max(6000.0, bx1 - bx0)
    b_wid_mm = max(4000.0, by1 - by0)
    mid_y_rel = 0.5 * b_wid_mm

    # Orientation correction factor per GB 50736
    orient_corr_map = {"north": 0.10, "east": 0.0, "west": 0.0, "south": -0.05}
    solar_gain_w_m2_map = {"north": 95.0, "east": 210.0, "west": 240.0, "south": 185.0}

    room_loads: list[dict[str, Any]] = []
    per_room_floor_heat_w: dict[tuple[str, int], int] = {}
    per_room_floor_cool_w: dict[tuple[str, int], int] = {}
    per_room_floor_secs: dict[tuple[str, int], int] = {}

    ordered_rooms = sorted(
        raw_rooms,
        key=lambda r: (
            round(float((r.get("centroid_mm") or [0.0, 0.0])[0]), 1),
            round(float((r.get("centroid_mm") or [0.0, 0.0])[1]), 1),
            str(r.get("room_id", "")),
        ),
    )

    for r_idx, rm in enumerate(ordered_rooms, start=1):
        rid = str(rm.get("room_id") or f"R{r_idx:02d}")
        rname = str(rm.get("room_name") or rid)
        area_m2 = float(rm.get("area_m2", 0.0))
        perim_m = float(rm.get("perimeter_m", 0.0))
        ext_len_m = float(rm.get("exterior_wall_length_m", 0.0))
        orients = [str(o).lower() for o in (rm.get("exterior_orientations") or [])]
        orient_add = max((orient_corr_map.get(o, 0.0) for o in orients), default=0.0)
        solar_irr = max((solar_gain_w_m2_map.get(o, 160.0) for o in orients), default=120.0)

        wall_win_area = ext_len_m * sh_m
        q_ext_base = wall_win_area * eff_ext_u * dt_heat * (1.0 + orient_add)
        q_inf = 0.278 * 1.29 * 1.005 * (area_m2 * sh_m * float(infiltration_ach)) * dt_heat
        # Interior rooms with zero exterior wall still receive baseline ventilation/partition heat allowance
        q_min_floor = 32.0 * area_m2

        fl_heat_map: dict[str, int] = {}
        fl_cool_map: dict[str, int] = {}
        fl_sec_map: dict[str, int] = {}
        for fl in range(1, n_floors + 1):
            q_roof = (area_m2 * float(roof_u_w_m2k) * dt_heat) if fl == n_floors else 0.0
            q_gnd = (area_m2 * float(ground_u_w_m2k) * 0.5 * dt_heat) if fl == 1 else 0.0
            q_heat_w = max(q_min_floor, q_ext_base + q_inf + q_roof + q_gnd)
            q_heat_int = max(120, int(round(q_heat_w)))

            q_cool_env = wall_win_area * eff_ext_u * dt_cool + (
                area_m2 * float(roof_u_w_m2k) * (dt_cool + 4.0) if fl == n_floors else 0.0
            )
            q_cool_sol = (wall_win_area * wwr) * solar_irr * 0.45 if ext_len_m > 0.05 else 0.0
            q_cool_int_gains = 45.0 * area_m2  # occupant + lighting + equipment sensible/latent load
            q_cool_int = max(150, int(round(q_cool_env + q_cool_sol + q_cool_int_gains)))

            secs = max(3, int(math.ceil(q_heat_int / max(30.0, float(radiator_watt_per_section)))))
            per_room_floor_heat_w[(rid, fl)] = q_heat_int
            per_room_floor_cool_w[(rid, fl)] = q_cool_int
            per_room_floor_secs[(rid, fl)] = secs
            fl_heat_map[f"{fl}F"] = q_heat_int
            fl_cool_map[f"{fl}F"] = q_cool_int
            fl_sec_map[f"{fl}F"] = secs

        room_loads.append(
            {
                "room_id": rid,
                "room_name": rname,
                "area_m2": round(area_m2, 4),
                "perimeter_m": round(perim_m, 4),
                "exterior_wall_length_m": round(ext_len_m, 4),
                "exterior_orientations": orients,
                "adjacent_rooms": list(rm.get("adjacent_rooms") or []),
                "heating_load_by_floor_w": fl_heat_map,
                "cooling_load_by_floor_w": fl_cool_map,
                "radiator_sections_by_floor": fl_sec_map,
                "total_heating_load_w": sum(fl_heat_map.values()),
                "total_cooling_load_w": sum(fl_cool_map.values()),
            }
        )

    # Cluster rooms into vertical double-pipe risers (1 riser per room column/side bay)
    bay_tol_mm = max(1800.0, 0.14 * b_len_mm)
    riser_clusters: list[dict[str, Any]] = []
    for rm in ordered_rooms:
        cx, cy = [float(v) for v in (rm.get("centroid_mm") or [bx0 + 2000.0, by0 + 2000.0])[:2]]
        rel_x = cx - bx0
        rel_y = cy - by0
        side: Literal["north", "south"] = "north" if rel_y >= mid_y_rel else "south"
        placed_cluster = None
        for cl in riser_clusters:
            if cl["side"] == side and abs(rel_x - cl["x_mm"]) <= bay_tol_mm:
                placed_cluster = cl
                break
        if placed_cluster is None:
            riser_clusters.append({"side": side, "x_mm": rel_x, "y_mm": rel_y, "rooms": [rm]})
        else:
            placed_cluster["rooms"].append(rm)
            placed_cluster["x_mm"] = sum((float(r["centroid_mm"][0]) - bx0) for r in placed_cluster["rooms"]) / len(
                placed_cluster["rooms"]
            )

    riser_clusters.sort(key=lambda c: (round(c["x_mm"], 1), 0 if c["side"] == "south" else 1))

    # Assign bay_index by X station
    bay_x_stations: list[float] = []
    for cl in riser_clusters:
        if not bay_x_stations or abs(cl["x_mm"] - bay_x_stations[-1]) > bay_tol_mm:
            bay_x_stations.append(cl["x_mm"])
        cl["bay_index"] = len(bay_x_stations) - 1

    dt_water = max(5.0, float(supply_temp_c) - float(return_temp_c))
    risers_out: list[RiserGroupNode] = []
    radiators_out: list[RadiatorGroupNode] = []
    pipe_segments_out: list[PipeSegmentEdge] = []
    floors_tuple = tuple(range(1, n_floors + 1))

    for r_i, cl in enumerate(riser_clusters, start=1):
        riser_id = f"L{r_i}"
        side_val = cl["side"]
        rx_rel = round(float(cl["x_mm"]), 1)
        ry_rel = round(b_wid_mm - 650.0 if side_val == "north" else 650.0, 1)
        r_rooms = cl["rooms"]
        room_ids_here = [str(rm.get("room_id") or "") for rm in r_rooms]
        room_range_s = f"{room_ids_here[0]}～{room_ids_here[-1]}" if len(room_ids_here) > 1 else room_ids_here[0]

        sec_by_fl_r: dict[str, int] = {}
        r_heat_w = 0
        for fl in floors_tuple:
            fl_s = sum(per_room_floor_secs[(str(rm.get("room_id")), fl)] for rm in r_rooms)
            sec_by_fl_r[f"{fl}F"] = fl_s
            r_heat_w += sum(per_room_floor_heat_w[(str(rm.get("room_id")), fl)] for rm in r_rooms)
            for rm_k, rm in enumerate(r_rooms):
                rid_m = str(rm.get("room_id"))
                rname_m = str(rm.get("room_name") or rid_m)
                secs_m = per_room_floor_secs[(rid_m, fl)]
                grp_secs = (secs_m // 2, secs_m - secs_m // 2) if secs_m > 20 else (secs_m,)
                rm_cx = float((rm.get("centroid_mm") or [bx0 + rx_rel, by0 + ry_rel])[0]) - bx0
                rad_x = round(rm_cx + (rm_k - 0.5 * (len(r_rooms) - 1)) * 250.0, 1)
                rad_y = round(b_wid_mm - 350.0 if side_val == "north" else 350.0, 1)
                z_fl_m = round((fl - 1) * sh_m, 3)
                node_id = f"RAD-{riser_id}-{fl}F-{rid_m}"
                is_corr = ("走廊" in rname_m) or ("过道" in rname_m) or ("CORR" in rid_m.upper())
                radiators_out.append(
                    RadiatorGroupNode(
                        node_id=node_id,
                        floor=fl,
                        room_id=rid_m,
                        room_name=rname_m,
                        riser_id=riser_id,
                        model=radiator_model,
                        total_sections=secs_m,
                        group_sections=grp_secs,
                        x_mm=rad_x,
                        y_mm=rad_y,
                        z_floor_m=z_fl_m,
                        orientation="horizontal",
                        is_corridor=is_corr,
                        branch_dn="DN15",
                    )
                )
                rad_flow = max(25, int(round((3600.0 * (per_room_floor_heat_w[(rid_m, fl)] / 1000.0)) / (4.187 * dt_water))))
                pipe_segments_out.append(
                    PipeSegmentEdge(
                        segment_id=f"BS-{node_id}",
                        role="branch_supply",
                        dn="DN15",
                        start_xyz_mm=(rx_rel - 150.0, ry_rel, z_fl_m * 1000.0 + 700.0),
                        end_xyz_mm=(rad_x, rad_y, z_fl_m * 1000.0 + 700.0),
                        nominal_length_m=max(0.8, round(abs(rad_x - rx_rel) / 1000.0 + 0.6, 2)),
                        flow_kg_h=rad_flow,
                        slope=0.01,
                        from_node=f"{riser_id}_SUPP",
                        to_node=node_id,
                        floor_visibility=(fl,),
                    )
                )
                pipe_segments_out.append(
                    PipeSegmentEdge(
                        segment_id=f"BR-{node_id}",
                        role="branch_return",
                        dn="DN15",
                        start_xyz_mm=(rad_x, rad_y, z_fl_m * 1000.0 + 150.0),
                        end_xyz_mm=(rx_rel + 150.0, ry_rel, z_fl_m * 1000.0 + 150.0),
                        nominal_length_m=max(0.8, round(abs(rad_x - rx_rel) / 1000.0 + 0.6, 2)),
                        flow_kg_h=rad_flow,
                        slope=0.01,
                        from_node=node_id,
                        to_node=f"{riser_id}_RETN",
                        floor_visibility=(fl,),
                    )
                )

        r_flow_kgh = max(50, int(round((3600.0 * (r_heat_w / 1000.0)) / (4.187 * dt_water))))
        diams_seg: dict[str, str] = {f"main_to_{n_floors}F": "DN20"}
        for fl_hi in range(n_floors, 1, -1):
            diams_seg[f"{fl_hi}F_to_{fl_hi - 1}F"] = "DN20"
        diams_seg["1F_to_main"] = "DN20"

        risers_out.append(
            RiserGroupNode(
                riser_id=riser_id,
                position_label=f"{cl['bay_index'] + 1}轴{'北' if side_val == 'north' else '南'}侧",
                room_range=room_range_s,
                side=side_val,
                bay_index=int(cl["bay_index"]),
                x_mm=rx_rel,
                y_mm=ry_rel,
                supply_offset_dx_mm=-150.0,
                return_offset_dx_mm=150.0,
                floors_served=floors_tuple,
                heat_load_w=r_heat_w,
                flow_kg_h=r_flow_kgh,
                total_room_sections=sum(sec_by_fl_r.values()),
                sections_by_floor=sec_by_fl_r,
                diameters_by_segment=diams_seg,
                loop_dp_kpa=14.0,
                balancing_dp_pa=3500,
                balancing_valve_dn="DN20",
            )
        )

    # Build top-supply / bottom-reverse-return main network connecting THERMAL_ENTRANCE to all risers
    roof_z_m = round(n_floors * sh_m, 3)
    z_supp_mm = round((roof_z_m - 0.45) * 1000.0, 1)
    z_retn_mm = -650.0
    z_tot_mm = -950.0
    total_flow_kgh = sum(r.flow_kg_h for r in risers_out)
    total_heat_kw = round(sum(r.heat_load_w for r in risers_out) / 1000.0, 3)

    pipe_segments_out.insert(
        0,
        PipeSegmentEdge(
            segment_id="G0",
            role="entrance_supply_riser",
            dn="DN50",
            start_xyz_mm=(-3500.0, mid_y_rel, z_retn_mm),
            end_xyz_mm=(450.0, mid_y_rel, z_supp_mm),
            nominal_length_m=round(roof_z_m + 4.5, 2),
            flow_kg_h=total_flow_kgh,
            from_node="THERMAL_ENTRANCE",
            to_node="SUPP_J0",
            floor_visibility=(1, n_floors),
        ),
    )

    bays_grouped: dict[int, list[RiserGroupNode]] = {}
    for rn in risers_out:
        bays_grouped.setdefault(rn.bay_index, []).append(rn)
    bay_indices = sorted(bays_grouped)

    rem_supp_flow = total_flow_kgh
    prev_supp_node = "SUPP_J0"
    prev_x = 450.0
    for idx_b, b_idx in enumerate(bay_indices, start=1):
        b_risers = bays_grouped[b_idx]
        bx_cur = sum(r.x_mm for r in b_risers) / len(b_risers)
        cur_supp_node = f"SUPP_B{idx_b}"
        seg_len_m = max(1.5, round(abs(bx_cur - prev_x) / 1000.0, 2))
        pipe_segments_out.append(
            PipeSegmentEdge(
                segment_id=f"G{idx_b}",
                role="supply_main",
                dn="DN40",
                start_xyz_mm=(prev_x, mid_y_rel, z_supp_mm),
                end_xyz_mm=(bx_cur, mid_y_rel, z_supp_mm),
                nominal_length_m=seg_len_m,
                flow_kg_h=max(50, rem_supp_flow),
                from_node=prev_supp_node,
                to_node=cur_supp_node,
                floor_visibility=(n_floors,),
            )
        )
        for br in b_risers:
            pipe_segments_out.append(
                PipeSegmentEdge(
                    segment_id=f"{br.riser_id}-S",
                    role="riser_supply",
                    dn="DN20",
                    start_xyz_mm=(br.x_mm - 150.0, br.y_mm, z_supp_mm),
                    end_xyz_mm=(br.x_mm - 150.0, br.y_mm, 250.0),
                    nominal_length_m=round(roof_z_m + abs(br.y_mm - mid_y_rel) / 1000.0, 2),
                    flow_kg_h=br.flow_kg_h,
                    from_node=cur_supp_node,
                    to_node=f"{br.riser_id}_SUPP",
                    floor_visibility=floors_tuple,
                )
            )
            rem_supp_flow -= br.flow_kg_h
        prev_supp_node = cur_supp_node
        prev_x = bx_cur

    acc_retn_flow = 0
    prev_retn_node: str | None = None
    prev_rx = 0.0
    for idx_b, b_idx in enumerate(bay_indices, start=1):
        b_risers = bays_grouped[b_idx]
        bx_cur = sum(r.x_mm for r in b_risers) / len(b_risers)
        cur_retn_node = f"RETN_B{idx_b}"
        for br in b_risers:
            pipe_segments_out.append(
                PipeSegmentEdge(
                    segment_id=f"{br.riser_id}-R",
                    role="riser_return",
                    dn="DN20",
                    start_xyz_mm=(br.x_mm + 150.0, br.y_mm, (n_floors - 1) * sh_m * 1000.0 + 650.0),
                    end_xyz_mm=(br.x_mm + 150.0, br.y_mm, z_retn_mm),
                    nominal_length_m=round(roof_z_m + abs(br.y_mm - mid_y_rel) / 1000.0, 2),
                    flow_kg_h=br.flow_kg_h,
                    from_node=f"{br.riser_id}_RETN",
                    to_node=cur_retn_node,
                    floor_visibility=floors_tuple,
                )
            )
            acc_retn_flow += br.flow_kg_h
        if prev_retn_node is not None:
            pipe_segments_out.append(
                PipeSegmentEdge(
                    segment_id=f"H{idx_b - 1}",
                    role="return_main",
                    dn="DN40",
                    start_xyz_mm=(prev_rx, mid_y_rel, z_retn_mm),
                    end_xyz_mm=(bx_cur, mid_y_rel, z_retn_mm),
                    nominal_length_m=max(1.5, round(abs(bx_cur - prev_rx) / 1000.0, 2)),
                    flow_kg_h=max(50, acc_retn_flow - sum(r.flow_kg_h for r in b_risers)),
                    from_node=prev_retn_node,
                    to_node=cur_retn_node,
                    floor_visibility=(1,),
                )
            )
        prev_retn_node = cur_retn_node
        prev_rx = bx_cur

    east_turn_x = prev_rx + 600.0
    if len(risers_out) >= 2 and prev_retn_node is not None:
        pipe_segments_out.append(
            PipeSegmentEdge(
                segment_id=f"H{len(bay_indices)}",
                role="return_main",
                dn="DN50",
                start_xyz_mm=(prev_rx, mid_y_rel, z_retn_mm),
                end_xyz_mm=(east_turn_x, mid_y_rel, z_retn_mm),
                nominal_length_m=1.2,
                flow_kg_h=total_flow_kgh,
                from_node=prev_retn_node,
                to_node="RETN_EAST_TURN",
                floor_visibility=(1,),
            )
        )
        pipe_segments_out.append(
            PipeSegmentEdge(
                segment_id="Z1",
                role="total_return_main",
                dn="DN50",
                start_xyz_mm=(east_turn_x, mid_y_rel, z_tot_mm),
                end_xyz_mm=(-3500.0, mid_y_rel, z_tot_mm),
                nominal_length_m=round((east_turn_x + 3500.0) / 1000.0, 1),
                flow_kg_h=total_flow_kgh,
                from_node="RETN_EAST_TURN",
                to_node="THERMAL_ENTRANCE",
                floor_visibility=(1,),
            )
        )
    elif prev_retn_node is not None:
        pipe_segments_out.append(
            PipeSegmentEdge(
                segment_id="H1",
                role="return_main",
                dn="DN32",
                start_xyz_mm=(prev_rx, mid_y_rel, z_retn_mm),
                end_xyz_mm=(-3500.0, mid_y_rel, z_retn_mm),
                nominal_length_m=max(2.0, round((prev_rx + 3500.0) / 1000.0, 1)),
                flow_kg_h=total_flow_kgh,
                from_node=prev_retn_node,
                to_node="THERMAL_ENTRANCE",
                floor_visibility=(1,),
            )
        )

    # Derive X/Y axes for building_grid
    v_axes = sorted(
        [float(a.get("x1", 0.0)) for a in (graph.get("axes") or []) if a.get("orientation") == "vertical"]
    ) or [bx0, bx1]
    h_axes = sorted(
        [float(a.get("y1", 0.0)) for a in (graph.get("axes") or []) if a.get("orientation") == "horizontal"]
    ) or [by0, by0 + 0.5 * b_wid_mm, by1]
    x_lbls = [str(i + 1) for i in range(len(v_axes))]
    y_lbls = [chr(ord("A") + i) for i in range(len(h_axes))]
    sx0_p, sy0_p = bx0 - 15000.0, by0 - 12000.0
    sx1_p, sy1_p = max(sx0_p + 84100.0, bx1 + 32000.0), max(sy0_p + 59400.0, by1 + 14000.0)
    floor_grid_item = {
        "sheet_outer_bounds_mm": [sx0_p, sy0_p, sx1_p, sy1_p],
        "building_origin_mm": [bx0, by0],
        "building_length_mm": b_len_mm,
        "building_width_mm": b_wid_mm,
        "x_axes_mm": v_axes,
        "x_axis_labels": x_lbls,
        "y_axes_mm": h_axes,
        "y_axis_labels": y_lbls,
    }
    building_grid = {
        "building_length_mm": b_len_mm,
        "building_width_mm": b_wid_mm,
        "story_height_mm": sh_m * 1000.0,
        "floors": {f"{fl}F": dict(floor_grid_item) for fl in floors_tuple},
    }

    total_area_m2 = round(sum(float(r["area_m2"]) for r in room_loads) * n_floors, 2)
    total_cool_w = sum(int(r["total_cooling_load_w"]) for r in room_loads)
    total_cool_kw = round(total_cool_w / 1000.0, 3)
    total_secs_all = sum(rad.total_sections for rad in radiators_out)
    total_grps_all = sum(len(rad.group_sections) for rad in radiators_out)

    devices_out = [
        SpecialtyDeviceNode(
            device_id="DEV-ENT",
            kind="thermal_entrance",
            name_zh="热力入口装置",
            spec=f"{supply_temp_c:g}/{return_temp_c:g}℃ 热量表+压差控制器+除污器",
            quantity=1,
            floor=1,
            xyz_mm=(-6500.0, mid_y_rel, 0.0),
        ),
        SpecialtyDeviceNode(
            device_id="DEV-BAL",
            kind="balancing_valve",
            name_zh="静态水力平衡阀",
            spec="DN20",
            quantity=len(risers_out),
            floor=1,
            xyz_mm=(risers_out[0].x_mm if risers_out else 0.0, mid_y_rel, z_retn_mm),
        ),
        SpecialtyDeviceNode(
            device_id="DEV-VENT",
            kind="air_vent",
            name_zh="自动排气阀",
            spec="DN15",
            quantity=len(risers_out) + 1,
            floor=n_floors,
            xyz_mm=(prev_x, mid_y_rel, z_supp_mm),
        ),
    ]

    schedule_out = [
        ScheduleEntry(1, "散热设备", radiator_model_short, radiator_model, "片", str(total_secs_all), f"共{total_grps_all}组"),
        ScheduleEntry(2, "平衡阀件", "数字锁定静态水力平衡阀", "DN15～DN32", "只", str(len(risers_out)), "各立管回水根部"),
        ScheduleEntry(3, "调控阀件", "散热器恒温控制阀+锁闭阀", "DN15/DN20", "套", str(total_grps_all), "每组散热器供回水支管"),
    ]

    base_model = HeatingNetworkModel(
        schema="hvac-heating-network/v1",
        project_name=project_name,
        organization=organization,
        advisors=advisors,
        design_standard="GB 50736-2012 / GB/T 50114-2010",
        parameters={
            "floors": n_floors,
            "story_height_m": sh_m,
            "roof_elevation_m": roof_z_m,
            "indoor_temp_c": indoor_temp_c,
            "outdoor_temp_c": outdoor_temp_c,
            "supply_temp_c": supply_temp_c,
            "return_temp_c": return_temp_c,
            "heated_area_m2": total_area_m2,
            "total_heat_load_kw": total_heat_kw,
            "total_cooling_load_kw": total_cool_kw,
            "design_flow_kg_h": total_flow_kgh,
            "total_radiator_sections": total_secs_all,
            "total_radiator_groups": total_grps_all,
            "radiator_code": radiator_model,
            "radiator_model_short": radiator_model_short,
            "return_arrangement": "reverse_return" if len(risers_out) >= 2 else "direct_return",
            "entrance_supply_dn": "DN50",
        },
        building_grid=building_grid,
        risers=risers_out,
        radiators=radiators_out,
        pipe_segments=pipe_segments_out,
        devices=devices_out,
        schedule_entries=schedule_out,
        design_notes=[
            f"1. 本模型由天正建筑 BIM 语义图 (cad-bim-semantic-graph/v1) 自动提取 {len(room_loads)} 间闭合房间生成，总采暖面积 {total_area_m2:g}m²。",
            f"2. 采暖设计热负荷 Q={total_heat_kw:g}kW，夏季冷负荷 Qc={total_cool_kw:g}kW，设计循环水量 G={total_flow_kgh}kg/h。",
        ],
    )

    sizing_res: dict[str, Any] | None = None
    final_model = base_model
    if auto_size:
        sizing_res = auto_size_hvac_hydraulics(base_model)
        final_model = sizing_res["optimized_model"]

    val_res = validate_heating_network_model(final_model)
    total_heat_w_all = sum(int(r["total_heating_load_w"]) for r in room_loads)
    return {
        "schema": "cad-bim-hvac-load-report/v1",
        "bim_graph_schema": str(graph.get("schema") or "cad-bim-semantic-graph/v1"),
        "room_count_per_floor": len(room_loads),
        "floors": n_floors,
        "total_floor_area_m2": total_area_m2,
        "total_heating_load_w": total_heat_w_all,
        "total_heating_load_kw": total_heat_kw,
        "total_cooling_load_w": total_cool_w,
        "total_cooling_load_kw": total_cool_kw,
        "specific_heating_load_w_m2": round(total_heat_w_all / max(1.0, total_area_m2), 2),
        "specific_cooling_load_w_m2": round(total_cool_w / max(1.0, total_area_m2), 2),
        "room_loads": room_loads,
        "model": final_model,
        "hydraulic_sizing": sizing_res,
        "validation": val_res,
    }
