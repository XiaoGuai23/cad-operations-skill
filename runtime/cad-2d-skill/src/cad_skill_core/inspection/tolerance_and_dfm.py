"""GB/T 1800 / ISO 286 Limits & Fits Solver, 1D Tolerance Stack-Up & Mechanical DFM Auditor.

Provides three deterministic mechanical design & review engines:
1. `solve_iso_fit`: Exact ISO 286-1 / GB/T 1800.1–1800.2 hole & shaft tolerance zone calculation (0 < D <= 500 mm,
   IT01..IT18, standard zones C..U / c..u), fit classification (clearance / transition / interference), and
   synchronized assembly + part dimension callouts;
2. `analyze_tolerance_stackup_1d`: Worst-case (极值法) and RSS statistical (均方根法) 1D tolerance chain solver
   with contributor variance sensitivity ranking;
3. `audit_mechanical_dfm`: Shop-floor DFM manufacturability checks on `DrawingSpec`, `Model3DSpec`, or `.dxf` files
   (blind-hole drill tip, deep-hole L/D ratio, shaft shoulder relief groove, wrench/edge margin, and thin walls).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
from pathlib import Path
import re
from typing import Any

import ezdxf

# ISO 286-1 / GB/T 1800.1 nominal diameter steps (mm): (lower_exclusive, upper_inclusive)
_DIAMETER_STEPS: tuple[tuple[float, float], ...] = (
    (0.0, 3.0),
    (3.0, 6.0),
    (6.0, 10.0),
    (10.0, 18.0),
    (18.0, 30.0),
    (30.0, 50.0),
    (50.0, 80.0),
    (80.0, 120.0),
    (120.0, 180.0),
    (180.0, 250.0),
    (250.0, 315.0),
    (315.0, 400.0),
    (400.0, 500.0),
)

# Exact ISO 286-1 standard tolerance table (values in micrometers, rows = 13 diameter steps, cols = IT5..IT12)
_IT_TABLE_UM: dict[int, tuple[float, ...]] = {
    5: (4, 5, 6, 8, 9, 11, 13, 15, 18, 20, 23, 25, 27),
    6: (6, 8, 9, 11, 13, 16, 19, 22, 25, 29, 32, 36, 40),
    7: (10, 12, 15, 18, 21, 25, 30, 35, 40, 46, 52, 57, 63),
    8: (14, 18, 22, 27, 33, 39, 46, 54, 63, 72, 81, 89, 97),
    9: (25, 30, 36, 43, 52, 62, 74, 87, 100, 115, 130, 140, 155),
    10: (40, 48, 58, 70, 84, 100, 120, 140, 160, 185, 210, 230, 250),
    11: (60, 75, 90, 110, 130, 160, 190, 220, 250, 290, 320, 360, 400),
    12: (100, 120, 150, 180, 210, 250, 300, 350, 400, 460, 520, 570, 630),
}

# Exact ISO 286-2 shaft fundamental deviations (um):
# For a..h: upper deviation `es` (<= 0); for k..u: lower deviation `ei` (>= 0)
_SHAFT_ES_A_TO_H_UM: dict[str, tuple[float, ...]] = {
    "c": (-60, -70, -80, -95, -110, -125, -145, -170, -190, -210, -230, -250, -270),
    "d": (-20, -30, -40, -50, -65, -80, -100, -120, -145, -170, -190, -210, -230),
    "e": (-14, -20, -25, -32, -40, -50, -60, -72, -85, -100, -110, -125, -135),
    "f": (-6, -10, -13, -16, -20, -25, -30, -36, -43, -50, -56, -62, -68),
    "g": (-2, -4, -5, -6, -7, -9, -10, -12, -14, -15, -17, -18, -20),
    "h": (0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
}

_SHAFT_EI_K_TO_U_UM: dict[str, tuple[float, ...]] = {
    "k_4_7": (0, 1, 1, 1, 2, 2, 2, 3, 3, 4, 4, 4, 5),
    "k_gt7": (0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
    "m": (2, 4, 6, 7, 8, 9, 11, 13, 15, 17, 20, 21, 23),
    "n": (4, 8, 10, 12, 15, 17, 20, 23, 27, 31, 34, 37, 40),
    "p": (6, 12, 15, 18, 22, 26, 32, 37, 43, 50, 56, 62, 68),
    "r": (10, 15, 19, 23, 28, 34, 41, 48, 55, 63, 70, 78, 86),
    "s": (14, 19, 23, 28, 35, 43, 53, 71, 92, 122, 158, 190, 232),
    "u": (18, 23, 28, 33, 41, 60, 87, 124, 170, 236, 315, 390, 490),
}

_SHAFT_J_EI_UM: dict[int, tuple[float, ...]] = {
    5: (-2, -2, -2, -3, -4, -5, -7, -9, -11, -13, -16, -18, -20),
    6: (-2, -2, -2, -3, -4, -5, -7, -9, -11, -13, -16, -18, -20),
    7: (-4, -4, -5, -6, -8, -10, -12, -15, -18, -21, -26, -28, -32),
    8: (-6, -8, -10, -12, -15, -18, -20, -22, -26, -29, -32, -36, -39),
}


def _step_index_and_dmean(nominal_mm: float) -> tuple[int, float]:
    if not (0.0 < nominal_mm <= 500.0):
        raise ValueError(f"nominal_mm must be in (0, 500] mm for GB/T 1800 / ISO 286, got {nominal_mm}")
    for idx, (lo, hi) in enumerate(_DIAMETER_STEPS):
        if lo < nominal_mm <= hi:
            d_low = 1.0 if lo == 0.0 else lo
            return idx, math.sqrt(d_low * hi)
    raise ValueError(f"nominal_mm out of range: {nominal_mm}")


def _it_tolerance_um(nominal_mm: float, grade: int) -> float:
    idx, d_mean = _step_index_and_dmean(nominal_mm)
    if grade in _IT_TABLE_UM:
        return float(_IT_TABLE_UM[grade][idx])
    i_um = 0.45 * (d_mean ** (1.0 / 3.0)) + 0.001 * d_mean
    if grade == 4:
        return round(7.0 * i_um, 1)
    if grade == 3:
        return round(4.5 * i_um, 1)
    if grade == 2:
        return round(2.7 * i_um, 1)
    if grade == 1:
        return round(1.8 * i_um, 1)
    if 13 <= grade <= 18:
        mult = 10.0 ** ((grade - 6) / 5.0) * 10.0
        return round(mult * i_um, 0)
    raise ValueError(f"unsupported IT grade: IT{grade}")


def _parse_zone_token(zone_str: str) -> tuple[str, int, bool]:
    m = re.fullmatch(r"\s*([A-Za-z]{1,2})(\d{1,2})\s*", zone_str)
    if not m:
        raise ValueError(f"invalid ISO/GB tolerance zone token: {zone_str!r} (expected e.g. 'H7', 'g6', 'js6')")
    letters = m.group(1)
    grade = int(m.group(2))
    is_hole = letters[0].isupper()
    return letters, grade, is_hole


def solve_single_zone_um(nominal_mm: float, zone_str: str) -> dict[str, Any]:
    """Return exact `(upper_um, lower_um)` for a single hole (`H7`) or shaft (`g6`) tolerance zone."""
    letters, grade, is_hole = _parse_zone_token(zone_str)
    idx, _ = _step_index_and_dmean(nominal_mm)
    it_um = _it_tolerance_um(nominal_mm, grade)
    low_let = letters.lower()

    if low_let == "js":
        half = 0.5 * it_um
        upper_um, lower_um = +half, -half
    elif not is_hole:
        # Shaft zone (lowercase)
        if low_let in _SHAFT_ES_A_TO_H_UM:
            es = float(_SHAFT_ES_A_TO_H_UM[low_let][idx])
            ei = es - it_um
            upper_um, lower_um = es, ei
        elif low_let == "j":
            ei = float(_SHAFT_J_EI_UM.get(grade, _SHAFT_J_EI_UM[7])[idx])
            upper_um, lower_um = ei + it_um, ei
        elif low_let == "k":
            tbl = _SHAFT_EI_K_TO_U_UM["k_4_7"] if 4 <= grade <= 7 else _SHAFT_EI_K_TO_U_UM["k_gt7"]
            ei = float(tbl[idx])
            upper_um, lower_um = ei + it_um, ei
        elif low_let in _SHAFT_EI_K_TO_U_UM:
            ei = float(_SHAFT_EI_K_TO_U_UM[low_let][idx])
            upper_um, lower_um = ei + it_um, ei
        else:
            raise ValueError(f"unsupported shaft fundamental deviation letter: {letters!r}")
    else:
        # Hole zone (uppercase) via ISO 286-1 general & special Delta mirror rules
        delta = (_it_tolerance_um(nominal_mm, grade) - _it_tolerance_um(nominal_mm, grade - 1)) if 3 <= grade <= 8 else 0.0
        if low_let in _SHAFT_ES_A_TO_H_UM:
            ei = -float(_SHAFT_ES_A_TO_H_UM[low_let][idx])
            es = ei + it_um
            upper_um, lower_um = es, ei
        elif low_let == "j":
            es_shaft_j = float(_SHAFT_J_EI_UM.get(grade, _SHAFT_J_EI_UM[7])[idx]) + it_um
            es = -float(_SHAFT_J_EI_UM.get(grade, _SHAFT_J_EI_UM[7])[idx]) - (it_um - es_shaft_j) + delta
            ei = es - it_um
            upper_um, lower_um = es, ei
        elif low_let == "k":
            tbl = _SHAFT_EI_K_TO_U_UM["k_4_7"] if 4 <= grade <= 7 else _SHAFT_EI_K_TO_U_UM["k_gt7"]
            es = -float(tbl[idx]) + (delta if grade <= 8 else 0.0)
            ei = es - it_um
            upper_um, lower_um = es, ei
        elif low_let in {"m", "n"}:
            es = -float(_SHAFT_EI_K_TO_U_UM[low_let][idx]) + (delta if grade <= 8 else 0.0)
            ei = es - it_um
            upper_um, lower_um = es, ei
        elif low_let in _SHAFT_EI_K_TO_U_UM:
            es = -float(_SHAFT_EI_K_TO_U_UM[low_let][idx]) + (delta if grade <= 7 else 0.0)
            ei = es - it_um
            upper_um, lower_um = es, ei
        else:
            raise ValueError(f"unsupported hole fundamental deviation letter: {letters!r}")

    return {
        "zone": f"{letters.upper() if is_hole else letters.lower()}{grade}",
        "kind": "hole" if is_hole else "shaft",
        "it_grade": grade,
        "it_um": round(it_um, 2),
        "upper_um": round(upper_um, 2),
        "lower_um": round(lower_um, 2),
        "upper_mm": round(upper_um / 1000.0, 4),
        "lower_mm": round(lower_um / 1000.0, 4),
    }


def _fmt_dev_mm(val_mm: float) -> str:
    if abs(val_mm) < 1e-7:
        return "0"
    s = f"{val_mm:+.4f}".rstrip("0").rstrip(".")
    return s


def parse_fit_callout(callout: str) -> tuple[float, str, str]:
    """Parse `'Ø40 H7/g6'`, `'⌀50H7/p6'`, or `'25 H8/f7'` into `(nominal_mm, hole_zone, shaft_zone)`."""
    m = re.search(
        r"[⌀ΦØø]?\s*(\d+(?:\.\d+)?)\s*([A-Z]{1,2}\d{1,2})\s*/\s*([a-z]{1,2}\d{1,2})",
        callout.strip(),
    )
    if not m:
        raise ValueError(f"cannot parse fit callout {callout!r}; expected e.g. 'Ø40 H7/g6'")
    return float(m.group(1)), m.group(2), m.group(3)


def solve_iso_fit(
    *,
    callout: str | None = None,
    nominal_mm: float | None = None,
    hole_zone: str = "H7",
    shaft_zone: str = "g6",
) -> dict[str, Any]:
    """Compute exact GB/T 1800 / ISO 286 hole-shaft fit deviations, clearance/interference & CAD dimension callouts."""
    if callout:
        nom, h_zone, s_zone = parse_fit_callout(callout)
    else:
        if nominal_mm is None:
            raise ValueError("provide either `callout` (e.g. 'Ø40 H7/g6') or `nominal_mm`")
        nom, h_zone, s_zone = float(nominal_mm), hole_zone, shaft_zone

    hole = solve_single_zone_um(nom, h_zone)
    shaft = solve_single_zone_um(nom, s_zone)
    if hole["kind"] != "hole" or shaft["kind"] != "shaft":
        raise ValueError(f"expected uppercase hole zone and lowercase shaft zone, got {h_zone}/{s_zone}")

    max_clear_um = hole["upper_um"] - shaft["lower_um"]
    min_clear_um = hole["lower_um"] - shaft["upper_um"]

    if min_clear_um >= 0.0:
        fit_type = "clearance"
        fit_type_zh = "间隙配合"
    elif max_clear_um <= 0.0:
        fit_type = "interference"
        fit_type_zh = "过盈配合"
    else:
        fit_type = "transition"
        fit_type_zh = "过渡配合"

    nom_s = f"{nom:g}"
    hole_call = f"⌀{nom_s} {hole['zone']}({_fmt_dev_mm(hole['upper_mm'])}/{_fmt_dev_mm(hole['lower_mm'])})"
    shaft_call = f"⌀{nom_s} {shaft['zone']}({_fmt_dev_mm(shaft['upper_mm'])}/{_fmt_dev_mm(shaft['lower_mm'])})"
    asm_call = f"⌀{nom_s} {hole['zone']}/{shaft['zone']}"

    return {
        "standard": "GB/T 1800.2 / ISO 286-2",
        "nominal_mm": nom,
        "fit_designation": f"{hole['zone']}/{shaft['zone']}",
        "fit_type": fit_type,
        "fit_type_zh": fit_type_zh,
        "hole": hole,
        "shaft": shaft,
        "max_clearance_mm": round(max_clear_um / 1000.0, 4),
        "min_clearance_mm": round(min_clear_um / 1000.0, 4),
        "synchronized_callouts": {
            "assembly_drawing": asm_call,
            "hole_part_drawing": hole_call,
            "shaft_part_drawing": shaft_call,
        },
    }


def analyze_tolerance_stackup_1d(
    chain: Sequence[Mapping[str, Any]],
    *,
    target_min_mm: float | None = None,
    target_max_mm: float | None = None,
) -> dict[str, Any]:
    """Solve 1D assembly tolerance stack-up via Worst-Case (极值法) and 3-sigma RSS (统计均方根法).

    Each contributor in `chain` supports:
      - `name`: str
      - `nominal_mm`: float
      - `upper_dev_mm` & `lower_dev_mm`: asymmetric deviations in mm (OR `plus_minus_mm`: symmetric)
      - `direction`: `+1` (increasing gap) or `-1` (decreasing gap), default `+1`
      - `cpk`: process capability (default `1.0` -> `3 sigma = half_tol`)
    """
    if not chain:
        raise ValueError("tolerance stackup chain must contain at least 1 contributor")

    mean_gap = 0.0
    wc_half_sum = 0.0
    rss_var_sum = 0.0
    breakdown: list[dict[str, Any]] = []

    for idx, item in enumerate(chain):
        name = str(item.get("name", f"dim_{idx + 1}"))
        nom = float(item["nominal_mm"])
        sign = float(item.get("direction", 1.0))
        if abs(sign) < 1e-6:
            raise ValueError(f"contributor {name!r} direction cannot be 0")
        if "plus_minus_mm" in item and item["plus_minus_mm"] is not None:
            pm = abs(float(item["plus_minus_mm"]))
            up, lo = +pm, -pm
        else:
            up = float(item.get("upper_dev_mm", 0.0))
            lo = float(item.get("lower_dev_mm", 0.0))
        if up < lo:
            raise ValueError(f"contributor {name!r} has upper_dev_mm ({up}) < lower_dev_mm ({lo})")
        cpk = max(0.33, float(item.get("cpk", 1.0)))
        mid_shift = 0.5 * (up + lo)
        half_tol = 0.5 * (up - lo)
        eff_mean = sign * (nom + mid_shift)
        eff_half = abs(sign) * half_tol
        sigma_3 = eff_half / cpk  # 3-sigma spread scaled by Cpk

        mean_gap += eff_mean
        wc_half_sum += eff_half
        rss_var_sum += sigma_3**2
        breakdown.append(
            {
                "name": name,
                "nominal_mm": nom,
                "direction": sign,
                "mean_contribution_mm": round(eff_mean, 5),
                "half_tolerance_mm": round(eff_half, 5),
                "var_term": sigma_3**2,
            }
        )

    rss_half = math.sqrt(rss_var_sum)
    for b in breakdown:
        pct = (100.0 * b.pop("var_term") / rss_var_sum) if rss_var_sum > 1e-12 else 0.0
        b["variance_share_pct"] = round(pct, 2)
    breakdown.sort(key=lambda r: r["variance_share_pct"], reverse=True)

    wc_min, wc_max = mean_gap - wc_half_sum, mean_gap + wc_half_sum
    rss_min, rss_max = mean_gap - rss_half, mean_gap + rss_half

    wc_ok = True
    rss_ok = True
    if target_min_mm is not None:
        wc_ok = wc_ok and (wc_min >= target_min_mm - 1e-7)
        rss_ok = rss_ok and (rss_min >= target_min_mm - 1e-7)
    if target_max_mm is not None:
        wc_ok = wc_ok and (wc_max <= target_max_mm + 1e-7)
        rss_ok = rss_ok and (rss_max <= target_max_mm + 1e-7)

    return {
        "status": "passed" if wc_ok else ("statistical_only" if rss_ok else "failed"),
        "contributor_count": len(chain),
        "nominal_closing_mm": round(mean_gap, 4),
        "worst_case": {
            "min_mm": round(wc_min, 4),
            "max_mm": round(wc_max, 4),
            "total_band_mm": round(2.0 * wc_half_sum, 4),
            "passed": bool(wc_ok),
        },
        "rss_3sigma": {
            "min_mm": round(rss_min, 4),
            "max_mm": round(rss_max, 4),
            "total_band_mm": round(2.0 * rss_half, 4),
            "passed": bool(rss_ok),
        },
        "sensitivity_ranking": breakdown,
    }


def audit_mechanical_dfm(
    *,
    dxf_path: Path | str | None = None,
    spec_dict: Mapping[str, Any] | None = None,
    min_wall_thickness_mm: float = 2.0,
    min_edge_margin_ratio: float = 1.2,
    max_hole_ld_ratio: float = 8.0,
) -> dict[str, Any]:
    """Audit a mechanical DXF drawing and/or spec dictionary for shop-floor DFM manufacturability risks."""
    issues: list[dict[str, Any]] = []
    notes_blob = ""

    if spec_dict is not None:
        notes_list = spec_dict.get("technical_notes") or spec_dict.get("notes") or []
        if isinstance(notes_list, Sequence) and not isinstance(notes_list, (str, bytes)):
            notes_blob += " ".join(str(x) for x in notes_list)
        # Check explicit features / blind holes / stepped shaft / shell thickness
        part_t = float(spec_dict.get("thickness_mm") or spec_dict.get("height_mm") or 0.0)
        for feat in spec_dict.get("features") or []:
            if not isinstance(feat, Mapping):
                continue
            fk = str(feat.get("kind", ""))
            d_val = float(feat.get("diameter_mm") or feat.get("diameter") or 0.0)
            depth_val = feat.get("depth_mm") or feat.get("depth")
            if depth_val is not None and d_val > 0:
                dep = float(depth_val)
                if part_t <= 0 or dep < part_t - 0.1:
                    if not feat.get("drill_tip_angle_deg") and not re.search(r"钻尖|118°|120°|平底|锪平", notes_blob):
                        issues.append(
                            {
                                "code": "DFM_BLIND_HOLE_DRILL_TIP_MISSING",
                                "severity": "warning",
                                "message_zh": f"盲孔 (⌀{d_val:g}×深{dep:g}mm) 未注明麻花钻 118°/120° 钻尖角或端铣平底工艺说明。",
                            }
                        )
                if dep / d_val > max_hole_ld_ratio:
                    issues.append(
                        {
                            "code": "DFM_DEEP_HOLE_RATIO_HIGH",
                            "severity": "warning",
                            "message_zh": f"深孔长径比 L/D={dep/d_val:.1f} > {max_hole_ld_ratio:g}，建议改为阶梯孔或注明深孔分级排屑钻削。",
                        }
                    )
            elif part_t > 0 and d_val > 0 and (part_t / d_val) > max_hole_ld_ratio:
                issues.append(
                    {
                        "code": "DFM_DEEP_HOLE_RATIO_HIGH",
                        "severity": "warning",
                        "message_zh": f"通孔长径比 L/D={part_t/d_val:.1f} > {max_hole_ld_ratio:g}，加工易偏斜。",
                    }
                )

        # Stepped shaft grinding relief groove check
        steps = spec_dict.get("steps") or []
        has_fine_finish = bool(re.search(r"Ra\s*(?:0\.4|0\.8|1\.6)", json.dumps(spec_dict, ensure_ascii=False) if isinstance(spec_dict, dict) else ""))
        if len(steps) >= 2 and has_fine_finish and not re.search(r"退刀槽|越程槽|圆角|R\d", notes_blob):
            issues.append(
                {
                    "code": "DFM_SHAFT_SHOULDER_RELIEF_MISSING",
                    "severity": "warning",
                    "message_zh": "精磨阶梯轴配合轴肩未发现砂轮越程槽/车削退刀槽（GB/T 6403.5）或过渡圆角要求。",
                }
            )

        # Shell wall thickness check
        wall_t = spec_dict.get("wall_thickness_mm") or spec_dict.get("wall_thickness")
        if wall_t is not None and float(wall_t) < min_wall_thickness_mm:
            issues.append(
                {
                    "code": "DFM_THIN_WALL_RISK",
                    "severity": "error",
                    "message_zh": f"壳体壁厚 {float(wall_t):g}mm 小于最小工艺壁厚阈值 {min_wall_thickness_mm:g}mm，易产生装夹变形或浇不足。",
                }
            )

    if dxf_path is not None:
        p = Path(dxf_path).expanduser().resolve(strict=True)
        doc = ezdxf.readfile(p)
        msp = doc.modelspace()
        circles: list[tuple[str, float, float, float]] = []
        poly_segments: list[tuple[float, float, float, float]] = []
        for ent in msp:
            if not ent.is_alive:
                continue
            lay = str(ent.dxf.get("layer", "")).upper()
            if lay in {"FRAME", "BORDER", "CENTER", "DIM", "TEXT", "HATCH"}:
                continue
            dt = ent.dxftype()
            if dt == "CIRCLE":
                circles.append((str(ent.dxf.handle).upper(), float(ent.dxf.center.x), float(ent.dxf.center.y), float(ent.dxf.radius)))
            elif dt == "LINE":
                poly_segments.append((float(ent.dxf.start.x), float(ent.dxf.start.y), float(ent.dxf.end.x), float(ent.dxf.end.y)))
            elif dt == "LWPOLYLINE":
                pts = [(float(pt[0]), float(pt[1])) for pt in ent.get_points("xy")]
                for a, b in zip(pts, pts[1:]):
                    poly_segments.append((a[0], a[1], b[0], b[1]))
                if ent.closed and len(pts) >= 3:
                    poly_segments.append((pts[-1][0], pts[-1][1], pts[0][0], pts[0][1]))

        # Check circle-to-circle thin ligament & wrench/edge margin
        for i in range(len(circles)):
            hi, xi, yi, ri = circles[i]
            di = 2.0 * ri
            for j in range(i + 1, len(circles)):
                hj, xj, yj, rj = circles[j]
                cdist = math.hypot(xi - xj, yi - yj)
                if cdist <= abs(ri - rj) + 1e-6:
                    # Concentric hub/outer flange circle: check radial wall thickness & wrench clearance
                    outer_r, inner_r = max(ri, rj), min(ri, rj)
                    wall_c = outer_r - inner_r
                    if 0.05 < wall_c < min_wall_thickness_mm:
                        issues.append(
                            {
                                "code": "DFM_THIN_WALL_RISK",
                                "severity": "error",
                                "handles": [hi, hj],
                                "wall_mm": round(wall_c, 3),
                                "message_zh": f"同心圆特征 ({hi}/{hj}) 径向壁厚仅 {wall_c:.2f}mm < {min_wall_thickness_mm:g}mm。",
                            }
                        )
                else:
                    ligament = cdist - (ri + rj)
                    if 0.0 < ligament < min_wall_thickness_mm:
                        issues.append(
                            {
                                "code": "DFM_THIN_WALL_RISK",
                                "severity": "error",
                                "handles": [hi, hj],
                                "wall_mm": round(ligament, 3),
                                "message_zh": f"相邻孔/圆特征 ({hi}/{hj}) 净壁厚仅 {ligament:.2f}mm < {min_wall_thickness_mm:g}mm，钻削易穿壁变形。",
                            }
                        )
                    # Check bolt hole to central hub boss wrench clearance (bolt d in [5..26], boss D >= 2.2*d)
                    small_r, big_r = min(ri, rj), max(ri, rj)
                    if 2.5 <= small_r <= 14.0 and big_r >= 2.2 * small_r and cdist > big_r + small_r:
                        wrench_need = 0.85 * small_r  # socket outer radius clearance beyond bolt radius
                        actual_clear = cdist - big_r - small_r
                        if actual_clear < wrench_need:
                            issues.append(
                                {
                                    "code": "DFM_WRENCH_CLEARANCE_INTERFERENCE",
                                    "severity": "warning",
                                    "handles": [hi, hj],
                                    "clear_mm": round(actual_clear, 2),
                                    "required_mm": round(wrench_need, 2),
                                    "message_zh": f"螺栓孔 (⌀{2*small_r:g}) 距相邻凸台外壁净距 {actual_clear:.2f}mm < 套筒扳手最小空间 {wrench_need:.2f}mm。",
                                }
                            )

            # Check small hole distance to straight plate edges
            if 1.5 <= ri <= 20.0 and poly_segments:
                min_seg_d = float("inf")
                for sx1, sy1, sx2, sy2 in poly_segments:
                    dx, dy = sx2 - sx1, sy2 - sy1
                    l2 = dx * dx + dy * dy
                    if l2 < 1e-9:
                        continue
                    t = max(0.0, min(1.0, ((xi - sx1) * dx + (yi - sy1) * dy) / l2))
                    d_pt = math.hypot(xi - (sx1 + t * dx), yi - (sy1 + t * dy))
                    if d_pt > ri + 1e-4:
                        min_seg_d = min(min_seg_d, d_pt)
                if min_seg_d < float("inf"):
                    edge_ligament = min_seg_d - ri
                    req_lig = max(min_wall_thickness_mm, (min_edge_margin_ratio - 0.5) * di)
                    if edge_ligament < min_wall_thickness_mm:
                        issues.append(
                            {
                                "code": "DFM_HOLE_EDGE_MARGIN_LOW",
                                "severity": "warning",
                                "handles": [hi],
                                "edge_ligament_mm": round(edge_ligament, 2),
                                "recommended_mm": round(req_lig, 2),
                                "message_zh": f"孔 ({hi}, ⌀{di:g}) 距板边净距仅 {edge_ligament:.2f}mm，存在孔边鼓包开裂风险。",
                            }
                        )

    has_err = any(i["severity"] == "error" for i in issues)
    return {
        "status": "failed" if has_err else ("warnings" if issues else "passed"),
        "issue_count": len(issues),
        "issues": issues,
    }


import json  # placed after pure tables for compact shaft check
