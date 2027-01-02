"""Highway Subgrade & Retaining Wall Stability Engine (JTG D30-2015 & JTG 3363-2019).

Implements deterministic, unit-safe roadbed earthwork and gravity/cantilever retaining wall checks:
1. Coulomb & Rankine active earth pressure (`compute_coulomb_active_earth_pressure`) with JTG D30-2015 §5.3.3
   vehicle equivalent soil surcharge height `h_eq` and strict Pa/kPa/m/mm unit normalization;
2. Anti-sliding (`Kc >= 1.30`), anti-overturning (`K0 >= 1.50`), ULS partial-factor stability
   (`gamma_G_favorable = 1.0`, `psi_Q_favorable = 0.0`, `gamma_G_earth = 1.4`, `gamma_Q = 1.4`),
   base resultant eccentricity (`|e| <= B/6` soil / `B/4` rock), and foundation bearing pressure verification
   (`check_retaining_wall_stability`);
3. Subgrade cross-section cut/fill prismoidal & average-end-area earthwork volume calculation
   (`compute_subgrade_earthwork`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
from pathlib import Path
from typing import Any, Literal

from cad_skill_core.dxf_metadata import save_dxf
import ezdxf


def _segments_properly_intersect_or_cross(
    a0: tuple[float, float],
    a1: tuple[float, float],
    b0: tuple[float, float],
    b1: tuple[float, float],
) -> bool:
    """Return True if two non-adjacent polygon segments intersect or touch improperly."""

    def _orient(p: tuple[float, float], q: tuple[float, float], r: tuple[float, float]) -> float:
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    def _on_seg(p: tuple[float, float], q: tuple[float, float], r: tuple[float, float]) -> bool:
        return (
            min(p[0], r[0]) - 1e-9 <= q[0] <= max(p[0], r[0]) + 1e-9
            and min(p[1], r[1]) - 1e-9 <= q[1] <= max(p[1], r[1]) + 1e-9
        )

    o1 = _orient(a0, a1, b0)
    o2 = _orient(a0, a1, b1)
    o3 = _orient(b0, b1, a0)
    o4 = _orient(b0, b1, a1)

    if (o1 > 1e-9 and o2 < -1e-9 or o1 < -1e-9 and o2 > 1e-9) and (
        o3 > 1e-9 and o4 < -1e-9 or o3 < -1e-9 and o4 > 1e-9
    ):
        return True
    if abs(o1) <= 1e-9 and _on_seg(a0, b0, a1):
        return True
    if abs(o2) <= 1e-9 and _on_seg(a0, b1, a1):
        return True
    if abs(o3) <= 1e-9 and _on_seg(b0, a0, b1):
        return True
    if abs(o4) <= 1e-9 and _on_seg(b0, a1, b1):
        return True
    return False


def _dedup_polygon_vertices(pts: Sequence[tuple[float, float]], tol: float = 1e-9) -> list[tuple[float, float]]:
    """Remove consecutive near-coincident vertices (including wrap-around closing duplicates)."""
    deduped: list[tuple[float, float]] = []
    for pt in pts:
        p = (float(pt[0]), float(pt[1]))
        if not deduped or math.hypot(p[0] - deduped[-1][0], p[1] - deduped[-1][1]) > tol:
            deduped.append(p)
    while len(deduped) >= 2 and math.hypot(deduped[-1][0] - deduped[0][0], deduped[-1][1] - deduped[0][1]) <= tol:
        deduped.pop()
    return deduped


def _polygon_area_and_centroid(pts: Sequence[tuple[float, float]]) -> tuple[float, float, float]:
    """Compute signed shoelace area and exact centroid (cx, cy) of a 2D simple polygon (CCW > 0)."""
    clean_pts = _dedup_polygon_vertices(pts)
    n = len(clean_pts)
    if n < 3:
        raise ValueError("retaining wall cross-section polygon requires at least 3 distinct vertices")
    twice_a = 0.0
    cx_acc = 0.0
    cy_acc = 0.0
    for i in range(n):
        x0, y0 = clean_pts[i]
        x1, y1 = clean_pts[(i + 1) % n]
        cross = x0 * y1 - x1 * y0
        twice_a += cross
        cx_acc += (x0 + x1) * cross
        cy_acc += (y0 + y1) * cross
    area = 0.5 * twice_a
    if area <= 1e-9:
        raise ValueError(
            f"physically impossible or self-intersecting retaining wall cross-section (signed area={area:.6f} <= 0)"
        )
    if n >= 4:
        for i in range(n):
            a0_p, a1_p = clean_pts[i], clean_pts[(i + 1) % n]
            for j in range(i + 2, n):
                if i == 0 and j == n - 1:
                    continue
                if _segments_properly_intersect_or_cross(a0_p, a1_p, clean_pts[j], clean_pts[(j + 1) % n]):
                    raise ValueError("self-intersecting retaining wall cross-section polygon")
    cx = cx_acc / (3.0 * twice_a)
    cy = cy_acc / (3.0 * twice_a)
    return area, cx, cy


def _clip_polygon_y_halfplane(
    pts: Sequence[tuple[float, float]],
    y_bound: float,
    *,
    keep_above: bool,
) -> list[tuple[float, float]]:
    """Clip a 2D polygon against horizontal line `y = y_bound` via Sutherland-Hodgman."""
    clean = _dedup_polygon_vertices(pts)
    if len(clean) < 3:
        return []

    def _inside(p: tuple[float, float]) -> bool:
        return (p[1] >= y_bound - 1e-12) if keep_above else (p[1] <= y_bound + 1e-12)

    out: list[tuple[float, float]] = []
    n = len(clean)
    for i in range(n):
        s_pt = clean[i]
        e_pt = clean[(i + 1) % n]
        s_in = _inside(s_pt)
        e_in = _inside(e_pt)
        if s_in and e_in:
            out.append(e_pt)
        elif s_in and not e_in:
            dy = e_pt[1] - s_pt[1]
            if abs(dy) > 1e-12:
                t = max(0.0, min(1.0, (y_bound - s_pt[1]) / dy))
                out.append((s_pt[0] + t * (e_pt[0] - s_pt[0]), y_bound))
        elif not s_in and e_in:
            dy = e_pt[1] - s_pt[1]
            if abs(dy) > 1e-12:
                t = max(0.0, min(1.0, (y_bound - s_pt[1]) / dy))
                out.append((s_pt[0] + t * (e_pt[0] - s_pt[0]), y_bound))
            out.append(e_pt)
    return _dedup_polygon_vertices(out)


def _length_to_m(value: float, unit: str = "m") -> float:
    u = str(unit).strip().lower()
    if u == "m":
        return float(value)
    if u == "cm":
        return float(value) * 0.01
    if u == "mm":
        return float(value) * 0.001
    raise ValueError(f"unsupported length unit {unit!r}; expected 'm', 'cm', or 'mm'")


def _pressure_to_kpa(value: float, unit: str = "kPa") -> float:
    u = str(unit).strip().lower()
    if u in {"kpa", "kn/m2", "kn/m^2"}:
        return float(value)
    if u in {"pa", "n/m2", "n/m^2"}:
        return float(value) * 1e-3
    if u in {"mpa", "n/mm2", "n/mm^2"}:
        return float(value) * 1e3
    raise ValueError(f"unsupported pressure unit {unit!r}; expected 'kPa', 'Pa', or 'MPa'")


def compute_jtg_vehicle_surcharge_heq(
    wall_height_m: float,
    backfill_gamma_kn_m3: float = 19.0,
    *,
    explicit_surcharge_q: float | None = None,
    surcharge_unit: str = "kPa",
) -> dict[str, float]:
    """Compute JTG D30-2015 §5.3.3 / JTG D60-2015 §4.3.4 vehicle equivalent soil surcharge height `h_eq` (m)."""
    if wall_height_m <= 0.0 or backfill_gamma_kn_m3 <= 0.0:
        raise ValueError("wall_height_m and backfill_gamma_kn_m3 must be > 0")
    if explicit_surcharge_q is not None:
        q_kpa = _pressure_to_kpa(explicit_surcharge_q, surcharge_unit)
        if q_kpa < 0.0:
            raise ValueError("explicit_surcharge_q must be >= 0")
        h_eq_m = q_kpa / backfill_gamma_kn_m3
    else:
        if wall_height_m <= 2.0:
            h_eq_m = 0.80
        elif wall_height_m >= 10.0:
            h_eq_m = 0.50
        else:
            h_eq_m = 0.80 - 0.30 * ((wall_height_m - 2.0) / 8.0)
        q_kpa = h_eq_m * backfill_gamma_kn_m3
    return {
        "h_eq_m": round(h_eq_m, 6),
        "equivalent_surcharge_kpa": round(q_kpa, 4),
    }


def compute_coulomb_active_earth_pressure(
    *,
    wall_height_m: float = 5.0,
    length_unit: str = "m",
    backfill_gamma_kn_m3: float = 19.0,
    backfill_phi_deg: float = 34.0,
    wall_back_alpha_deg: float = 0.0,
    wall_friction_delta_deg: float | None = None,
    backfill_slope_beta_deg: float = 0.0,
    vehicle_surcharge_q: float | None = None,
    surcharge_unit: str = "kPa",
    method: Literal["coulomb", "rankine"] = "coulomb",
    submerged_height_m: float = 0.0,
    seismic_kh: float = 0.0,
) -> dict[str, Any]:
    """Compute active earth thrust per meter of retaining wall (kN/m) via Coulomb/Rankine + Mononobe-Okabe.

    Angle convention (`wall_back_alpha_deg` measured from vertical, aligned with `x_tr = x_heel + h * tan(alpha)`):
    - `alpha = 0`: vertical wall back;
    - `alpha > 0`: inclined toward retained backfill (`仰斜式` resting on slope, reduces `Ka`; thrust inclination below horizontal is `delta - alpha`, yielding upward lift `E_ay < 0` when `alpha > delta`);
    - `alpha < 0`: inclined toward front toe (`俯斜式` supporting backfill above wall back, increases `Ka` and downward `E_ay` via `delta - alpha > 0`).
    """
    h_m = _length_to_m(wall_height_m, length_unit)
    if not math.isfinite(h_m) or not math.isfinite(backfill_gamma_kn_m3) or h_m <= 0.0 or backfill_gamma_kn_m3 <= 0.0:
        raise ValueError("wall_height_m and backfill_gamma_kn_m3 must be finite and > 0")
    if not math.isfinite(backfill_phi_deg) or not (5.0 <= backfill_phi_deg <= 60.0):
        raise ValueError(f"backfill_phi_deg must be within [5, 60], got {backfill_phi_deg}")
    if not math.isfinite(wall_back_alpha_deg) or abs(wall_back_alpha_deg) > 35.0:
        raise ValueError(f"wall_back_alpha_deg must be within [-35, 35], got {wall_back_alpha_deg}")
    if not math.isfinite(backfill_slope_beta_deg) or backfill_slope_beta_deg >= backfill_phi_deg:
        raise ValueError(
            f"backfill_slope_beta_deg ({backfill_slope_beta_deg}) must be < backfill_phi_deg ({backfill_phi_deg})"
        )

    m_norm = str(method).strip().lower()
    if m_norm not in {"coulomb", "rankine"}:
        raise ValueError(f"method must be 'coulomb' or 'rankine', got {method!r}")

    if m_norm == "rankine":
        alpha_deg = 0.0
        delta_deg = 0.0
        beta_rad = math.radians(backfill_slope_beta_deg)
        phi_rad = math.radians(backfill_phi_deg)
        if abs(backfill_slope_beta_deg) < 1e-9:
            ka = math.tan(math.radians(45.0) - 0.5 * phi_rad) ** 2
        else:
            cos_b = math.cos(beta_rad)
            disc_r = max(0.0, cos_b * cos_b - math.cos(phi_rad) ** 2)
            ka = cos_b * (cos_b - math.sqrt(disc_r)) / (cos_b + math.sqrt(disc_r))
        inclination_rad = beta_rad
    else:
        alpha_deg = float(wall_back_alpha_deg)
        delta_deg = float(0.5 * backfill_phi_deg if wall_friction_delta_deg is None else wall_friction_delta_deg)
        if not math.isfinite(delta_deg) or delta_deg < 0.0 or delta_deg > backfill_phi_deg:
            raise ValueError(f"wall_friction_delta_deg must be in [0, phi], got {delta_deg}")
        phi_rad = math.radians(backfill_phi_deg)
        alpha_rad = math.radians(alpha_deg)
        delta_rad = math.radians(delta_deg)
        beta_rad = math.radians(backfill_slope_beta_deg)

        # Wall back connects (x_heel, y_heel) -> (x_heel + H * tan(alpha), y_heel + H), i.e., JTG alpha_jtg = -alpha.
        num = math.cos(phi_rad + alpha_rad) ** 2
        sin_prod = math.sin(phi_rad + delta_rad) * math.sin(phi_rad - beta_rad)
        cos_den = math.cos(delta_rad - alpha_rad)
        cos_beta_term = math.cos(alpha_rad + beta_rad)
        cos_prod = cos_den * cos_beta_term
        if cos_den <= 1e-9 or cos_beta_term <= 1e-9 or cos_prod <= 1e-9 or sin_prod < 0.0:
            raise ValueError("invalid Coulomb wedge geometry for supplied angles")
        sqrt_term = math.sqrt(sin_prod / cos_prod)
        den = (math.cos(alpha_rad) ** 2) * cos_den * ((1.0 + sqrt_term) ** 2)
        if den <= 1e-9:
            raise ValueError("invalid Coulomb wedge denominator <= 0")
        ka = num / den
        inclination_rad = delta_rad - alpha_rad

    surcharge_info = compute_jtg_vehicle_surcharge_heq(
        h_m,
        backfill_gamma_kn_m3,
        explicit_surcharge_q=vehicle_surcharge_q,
        surcharge_unit=surcharge_unit,
    )
    h_eq_m = surcharge_info["h_eq_m"]

    hw = min(h_m, max(0.0, float(submerged_height_m)))
    if hw > 1e-9:
        h_dry = max(0.0, h_m - hw)
        gamma_sub = max(1.0, backfill_gamma_kn_m3 - 9.81)
        e_dry = 0.5 * backfill_gamma_kn_m3 * (h_dry**2) * ka
        z_dry = hw + h_dry / 3.0
        e_rect = backfill_gamma_kn_m3 * h_dry * hw * ka
        z_rect = 0.5 * hw
        e_sub = 0.5 * gamma_sub * (hw**2) * ka
        z_sub = hw / 3.0
        ea_soil_static = e_dry + e_rect + e_sub
        z_soil_static = (
            (e_dry * z_dry + e_rect * z_rect + e_sub * z_sub) / ea_soil_static
            if ea_soil_static > 1e-12
            else h_m / 3.0
        )
    else:
        ea_soil_static = 0.5 * backfill_gamma_kn_m3 * (h_m**2) * ka
        z_soil_static = h_m / 3.0

    kae = ka
    delta_ea_seismic = 0.0
    if not math.isfinite(float(seismic_kh)) or float(seismic_kh) < 0.0:
        raise ValueError(f"seismic_kh must be finite and >= 0, got {seismic_kh}")
    if float(seismic_kh) > 1e-12:
        theta_rad = math.atan(float(seismic_kh))
        alpha_mo = 0.0 if m_norm == "rankine" else math.radians(alpha_deg)
        delta_mo = beta_rad if m_norm == "rankine" else math.radians(delta_deg)
        slope_margin_mo = phi_rad - beta_rad - theta_rad
        if slope_margin_mo <= 1e-9:
            raise ValueError(
                f"SEISMIC_SLOPE_INSTABILITY: seismic angle theta={math.degrees(theta_rad):.2f}° >= "
                f"phi - beta = {math.degrees(phi_rad - beta_rad):.2f}° (Mononobe-Okabe dynamic slope failure)"
            )
        num_mo = math.cos(phi_rad + alpha_mo - theta_rad) ** 2
        sin_prod_mo = math.sin(phi_rad + delta_mo) * math.sin(slope_margin_mo)
        cos_den_mo = math.cos(delta_mo - alpha_mo + theta_rad)
        cos_beta_mo = math.cos(alpha_mo + beta_rad)
        cos_prod_mo = cos_den_mo * cos_beta_mo
        if sin_prod_mo < 0.0 or cos_den_mo <= 1e-9 or cos_beta_mo <= 1e-9 or cos_prod_mo <= 1e-9:
            raise ValueError(
                "SEISMIC_SLOPE_INSTABILITY: unstable Mononobe-Okabe wedge (radicand < 0 or denominator <= 0)"
            )
        sqrt_mo = math.sqrt(sin_prod_mo / cos_prod_mo)
        den_mo = math.cos(theta_rad) * (math.cos(alpha_mo) ** 2) * cos_den_mo * ((1.0 + sqrt_mo) ** 2)
        if den_mo <= 1e-9:
            raise ValueError("SEISMIC_SLOPE_INSTABILITY: Mononobe-Okabe denominator <= 0")
        kae = max(ka, num_mo / den_mo)
        d_kae = max(0.0, kae - ka)
        delta_ea_soil = 0.5 * backfill_gamma_kn_m3 * (h_m**2) * d_kae
        delta_ea_surcharge = backfill_gamma_kn_m3 * h_eq_m * h_m * d_kae
        delta_ea_seismic = delta_ea_soil + delta_ea_surcharge
        ea_soil = ea_soil_static + delta_ea_soil
        z_soil_m = (
            (ea_soil_static * z_soil_static + delta_ea_soil * (0.5 * h_m)) / ea_soil
            if ea_soil > 1e-12
            else h_m / 3.0
        )
        ea_surcharge = backfill_gamma_kn_m3 * h_eq_m * h_m * kae
    else:
        ea_soil = ea_soil_static
        z_soil_m = z_soil_static
        ea_surcharge = backfill_gamma_kn_m3 * h_eq_m * h_m * ka

    ea_total = ea_soil + ea_surcharge

    cos_inc = math.cos(inclination_rad)
    sin_inc = math.sin(inclination_rad)
    eax_soil = ea_soil * cos_inc
    eay_soil = ea_soil * sin_inc
    eax_surcharge = ea_surcharge * cos_inc
    eay_surcharge = ea_surcharge * sin_inc

    z_surcharge_m = 0.5 * h_m
    z_resultant_m = (
        (ea_soil * z_soil_m + ea_surcharge * z_surcharge_m) / ea_total
        if ea_total > 1e-12
        else z_soil_m
    )

    out_ep: dict[str, Any] = {
        "code": "JTG D30-2015",
        "method": m_norm,
        "wall_height_m": round(h_m, 4),
        "ka": round(ka, 6),
        "h_eq_m": round(h_eq_m, 6),
        "equivalent_surcharge_kpa": surcharge_info["equivalent_surcharge_kpa"],
        "thrust_inclination_deg": round(math.degrees(inclination_rad), 4),
        "ea_soil_kn_m": round(ea_soil, 4),
        "ea_surcharge_kn_m": round(ea_surcharge, 4),
        "ea_total_kn_m": round(ea_total, 4),
        "eax_soil_kn_m": round(eax_soil, 4),
        "eay_soil_kn_m": round(eay_soil, 4),
        "eax_surcharge_kn_m": round(eax_surcharge, 4),
        "eay_surcharge_kn_m": round(eay_surcharge, 4),
        "eax_total_kn_m": round(eax_soil + eax_surcharge, 4),
        "eay_total_kn_m": round(eay_soil + eay_surcharge, 4),
        "lever_arm_soil_m": round(z_soil_m, 4),
        "lever_arm_surcharge_m": round(z_surcharge_m, 4),
        "lever_arm_resultant_m": round(z_resultant_m, 4),
    }
    if float(seismic_kh) > 1e-12:
        out_ep["kae"] = round(kae, 6)
        out_ep["ea_seismic_increment_kn_m"] = round(delta_ea_seismic, 4)
    if hw > 1e-9:
        out_ep["submerged_height_m"] = round(hw, 4)
    return out_ep


_RETAINING_WALL_PARAM_ALIASES: tuple[tuple[str, tuple[str, ...], Any], ...] = (
    ("wall_height_m", ("wall_height_m", "height_m", "H_m", "h_m"), 5.0),
    ("top_width_m", ("top_width_m", "crest_width_m", "b_top_m"), 0.80),
    ("base_width_m", ("base_width_m", "bottom_width_m", "B_m", "b_base_m"), 2.60),
    ("toe_projection_m", ("toe_projection_m", "toe_width_m", "b_toe_m"), 0.0),
    ("heel_projection_m", ("heel_projection_m", "heel_width_m", "b_heel_m"), 0.0),
    ("base_slab_thick_m", ("base_slab_thick_m", "slab_thickness_m", "h_slab_m"), 0.0),
    ("front_batter_slope", ("front_batter_slope", "batter_slope", "front_slope"), None),
    ("length_unit", ("length_unit", "unit"), "m"),
    (
        "wall_unit_weight_kn_m3",
        (
            "wall_unit_weight_kn_m3",
            "wall_gamma_kn_m3",
            "concrete_gamma_kn_m3",
            "masonry_gamma_kn_m3",
            "gamma_wall_kn_m3",
        ),
        24.0,
    ),
    (
        "backfill_gamma_kn_m3",
        ("backfill_gamma_kn_m3", "soil_gamma_kn_m3", "gamma_soil_kn_m3", "gamma_backfill_kn_m3"),
        19.0,
    ),
    ("backfill_phi_deg", ("backfill_phi_deg", "phi_deg", "internal_friction_angle_deg"), 34.0),
    ("wall_back_alpha_deg", ("wall_back_alpha_deg", "alpha_deg", "back_batter_angle_deg"), 0.0),
    ("wall_friction_delta_deg", ("wall_friction_delta_deg", "delta_deg"), None),
    ("backfill_slope_beta_deg", ("backfill_slope_beta_deg", "beta_deg", "slope_angle_deg"), 0.0),
    ("base_tilt_tan_alpha0", ("base_tilt_tan_alpha0", "base_slope_tan", "tan_alpha0"), 0.0),
    ("base_friction_mu", ("base_friction_mu", "friction_coeff", "mu"), 0.45),
    (
        "allowable_bearing_fa_kpa",
        ("allowable_bearing_fa_kpa", "fa_kpa", "allowable_bearing_kpa", "bearing_capacity_kpa"),
        260.0,
    ),
    ("bearing_unit", ("bearing_unit",), "kPa"),
    ("foundation_type", ("foundation_type",), "soil"),
    ("earth_pressure_method", ("earth_pressure_method", "method"), "coulomb"),
    (
        "vehicle_surcharge_q",
        ("vehicle_surcharge_q", "surcharge_q_kpa", "surcharge_kpa", "live_surcharge_q"),
        None,
    ),
    ("surcharge_unit", ("surcharge_unit",), "kPa"),
    (
        "min_sliding_kc",
        ("min_sliding_kc", "min_fs_sliding", "fs_sliding_min", "sliding_fs_min", "kc_min", "required_kc"),
        1.30,
    ),
    (
        "min_overturning_k0",
        (
            "min_overturning_k0",
            "min_fs_overturning",
            "fs_overturning_min",
            "overturning_fs_min",
            "k0_min",
            "required_k0",
        ),
        1.50,
    ),
    ("gamma_0", ("gamma_0",), 1.0),
    ("gamma_g_favorable", ("gamma_g_favorable",), 1.0),
    ("gamma_g_earth_unfavorable", ("gamma_g_earth_unfavorable",), 1.4),
    ("gamma_q_unfavorable", ("gamma_q_unfavorable",), 1.4),
    ("psi_q_favorable_heel", ("psi_q_favorable_heel",), 0.0),
    ("gamma_r_sliding", ("gamma_r_sliding",), None),
    ("gamma_r_overturn", ("gamma_r_overturn",), None),
    ("water_table_height_m", ("water_table_height_m", "water_height_m"), None),
    ("groundwater_depth_m", ("groundwater_depth_m", "water_table_depth_m"), None),
    ("seismic_kh", ("seismic_kh", "kh", "horizontal_seismic_coeff"), 0.0),
    ("passive_earth_pressure_coeff", ("passive_earth_pressure_coeff", "kp"), None),
    ("passive_depth_m", ("passive_depth_m",), None),
)

_KNOWN_RETAINING_ALIAS_MAP: dict[str, str] = {
    alias: canonical
    for canonical, aliases, _ in _RETAINING_WALL_PARAM_ALIASES
    for alias in aliases
}

_FLOAT_RETAINING_FIELDS: frozenset[str] = frozenset(
    {
        "wall_height_m",
        "top_width_m",
        "base_width_m",
        "toe_projection_m",
        "heel_projection_m",
        "base_slab_thick_m",
        "wall_unit_weight_kn_m3",
        "backfill_gamma_kn_m3",
        "backfill_phi_deg",
        "wall_back_alpha_deg",
        "backfill_slope_beta_deg",
        "base_tilt_tan_alpha0",
        "base_friction_mu",
        "allowable_bearing_fa_kpa",
        "min_sliding_kc",
        "min_overturning_k0",
        "gamma_0",
        "gamma_g_favorable",
        "gamma_g_earth_unfavorable",
        "gamma_q_unfavorable",
        "psi_q_favorable_heel",
        "seismic_kh",
    }
)

_OPT_FLOAT_RETAINING_FIELDS: frozenset[str] = frozenset(
    {
        "front_batter_slope",
        "wall_friction_delta_deg",
        "vehicle_surcharge_q",
        "gamma_r_sliding",
        "gamma_r_overturn",
        "water_table_height_m",
        "groundwater_depth_m",
        "passive_earth_pressure_coeff",
        "passive_depth_m",
    }
)


def _build_retaining_wall_stability_kwargs(params: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize retaining-wall geometry, soil, load, and safety-factor parameters & common aliases."""
    out: dict[str, Any] = {}
    for canonical, aliases, default in _RETAINING_WALL_PARAM_ALIASES:
        val = default
        for k in aliases:
            if k in params and params[k] is not None:
                val = params[k]
                break
        if canonical in _FLOAT_RETAINING_FIELDS:
            out[canonical] = float(val)
        elif canonical in _OPT_FLOAT_RETAINING_FIELDS:
            out[canonical] = None if val is None else float(val)
        else:
            out[canonical] = str(val)
    if out["passive_earth_pressure_coeff"] is not None and out["passive_depth_m"] is None:
        if "embedment_depth_m" in params and params["embedment_depth_m"] is not None:
            out["passive_depth_m"] = float(params["embedment_depth_m"])
        elif "embedment_depth_mm" in params and params["embedment_depth_mm"] is not None:
            u_cur = str(out["length_unit"]).strip().lower()
            mm_val = float(params["embedment_depth_mm"])
            out["passive_depth_m"] = (
                mm_val if u_cur == "mm" else (mm_val * 0.1 if u_cur == "cm" else mm_val * 0.001)
            )
    return out


def check_retaining_wall_stability(
    params: Mapping[str, Any] | None = None,
    *,
    wall_height_m: float = 5.0,
    top_width_m: float = 0.80,
    base_width_m: float = 2.60,
    toe_projection_m: float = 0.0,
    heel_projection_m: float = 0.0,
    base_slab_thick_m: float = 0.0,
    front_batter_slope: float | None = None,
    length_unit: str = "m",
    wall_unit_weight_kn_m3: float = 24.0,
    backfill_gamma_kn_m3: float = 19.0,
    backfill_phi_deg: float = 34.0,
    wall_back_alpha_deg: float = 0.0,
    wall_friction_delta_deg: float | None = None,
    backfill_slope_beta_deg: float = 0.0,
    base_tilt_tan_alpha0: float = 0.0,
    base_friction_mu: float = 0.45,
    allowable_bearing_fa_kpa: float = 260.0,
    bearing_unit: str = "kPa",
    foundation_type: Literal["soil", "rock"] = "soil",
    earth_pressure_method: Literal["coulomb", "rankine"] = "coulomb",
    vehicle_surcharge_q: float | None = None,
    surcharge_unit: str = "kPa",
    min_sliding_kc: float = 1.30,
    min_overturning_k0: float = 1.50,
    gamma_0: float = 1.0,
    gamma_g_favorable: float = 1.0,
    gamma_g_earth_unfavorable: float = 1.4,
    gamma_q_unfavorable: float = 1.4,
    psi_q_favorable_heel: float = 0.0,
    gamma_r_sliding: float | None = None,
    gamma_r_overturn: float | None = None,
    water_table_height_m: float | None = None,
    groundwater_depth_m: float | None = None,
    seismic_kh: float = 0.0,
    passive_earth_pressure_coeff: float | None = None,
    passive_depth_m: float | None = None,
    **aliases: Any,
) -> dict[str, Any]:
    """Verify highway gravity/cantilever retaining wall sliding, overturning, eccentricity & bearing stability.

    Enforces JTG D30-2015 Table 5.4.2-1 & §5.4.4-§5.4.6 partial-factor rules:
    - Favorable permanent self-weight / heel-soil weight MUST use `gamma_g_favorable <= 1.0` (never 1.2!);
    - Favorable live surcharge over heel slab uses `psi_q_favorable_heel == 0.0` during sliding/overturning resistance;
    - Upward vertical earth/live surcharge thrust (`eay < 0` on overhanging walls `alpha + delta < 0`) is UNFAVORABLE
      and MUST be amplified by `gamma_g_earth_unfavorable` / `gamma_q_unfavorable` (never zeroed by `psi_q`!);
    - Unfavorable lateral thrust (`1.4`) is NEVER mixed into favorable normal friction force on inclined bases;
    - ULS sliding/overturning resistance partial factors (`gamma_r_sliding`, `gamma_r_overturn`) ensure any design
      with characteristic `Kc < min_sliding_kc` or `K0 < min_overturning_k0` also fails ULS verification.
    """
    if params is not None or aliases:
        _extra_draft_keys = {
            "embedment_depth_m",
            "embedment_depth_mm",
            "filter_thick_m",
            "filter_thick_mm",
            "cushion_thick_m",
            "cushion_thick_mm",
            "weep_hole_dia_mm",
            "weep_hole_slope",
            "weep_hole_vertical_spacing_m",
            "weep_hole_vertical_spacing_mm",
        }
        for k_al in aliases:
            if k_al not in _KNOWN_RETAINING_ALIAS_MAP and k_al not in _extra_draft_keys:
                raise TypeError(f"check_retaining_wall_stability() got an unexpected keyword argument {k_al!r}")
        if params is not None:
            merged_in: dict[str, Any] = dict(params)
            merged_in.update(aliases)
            norm_in = _build_retaining_wall_stability_kwargs(merged_in)
            return check_retaining_wall_stability(**norm_in)
        local_Explicit: dict[str, Any] = {
            "wall_height_m": wall_height_m,
            "top_width_m": top_width_m,
            "base_width_m": base_width_m,
            "toe_projection_m": toe_projection_m,
            "heel_projection_m": heel_projection_m,
            "base_slab_thick_m": base_slab_thick_m,
            "front_batter_slope": front_batter_slope,
            "length_unit": length_unit,
            "wall_unit_weight_kn_m3": wall_unit_weight_kn_m3,
            "backfill_gamma_kn_m3": backfill_gamma_kn_m3,
            "backfill_phi_deg": backfill_phi_deg,
            "wall_back_alpha_deg": wall_back_alpha_deg,
            "wall_friction_delta_deg": wall_friction_delta_deg,
            "backfill_slope_beta_deg": backfill_slope_beta_deg,
            "base_tilt_tan_alpha0": base_tilt_tan_alpha0,
            "base_friction_mu": base_friction_mu,
            "allowable_bearing_fa_kpa": allowable_bearing_fa_kpa,
            "bearing_unit": bearing_unit,
            "foundation_type": foundation_type,
            "earth_pressure_method": earth_pressure_method,
            "vehicle_surcharge_q": vehicle_surcharge_q,
            "surcharge_unit": surcharge_unit,
            "min_sliding_kc": min_sliding_kc,
            "min_overturning_k0": min_overturning_k0,
            "gamma_0": gamma_0,
            "gamma_g_favorable": gamma_g_favorable,
            "gamma_g_earth_unfavorable": gamma_g_earth_unfavorable,
            "gamma_q_unfavorable": gamma_q_unfavorable,
            "psi_q_favorable_heel": psi_q_favorable_heel,
            "gamma_r_sliding": gamma_r_sliding,
            "gamma_r_overturn": gamma_r_overturn,
            "water_table_height_m": water_table_height_m,
            "groundwater_depth_m": groundwater_depth_m,
            "seismic_kh": seismic_kh,
            "passive_earth_pressure_coeff": passive_earth_pressure_coeff,
            "passive_depth_m": passive_depth_m,
        }
        for k_al, v_al in aliases.items():
            if v_al is None:
                continue
            if k_al == "embedment_depth_m":
                if local_Explicit["passive_earth_pressure_coeff"] is not None and local_Explicit["passive_depth_m"] is None:
                    local_Explicit["passive_depth_m"] = float(v_al)
                continue
            if k_al == "embedment_depth_mm":
                if local_Explicit["passive_earth_pressure_coeff"] is not None and local_Explicit["passive_depth_m"] is None:
                    u_cur = str(local_Explicit["length_unit"]).strip().lower()
                    mm_val = float(v_al)
                    local_Explicit["passive_depth_m"] = mm_val if u_cur == "mm" else (mm_val * 0.1 if u_cur == "cm" else mm_val * 0.001)
                continue
            if k_al in _extra_draft_keys:
                continue
            canon_k = _KNOWN_RETAINING_ALIAS_MAP[k_al]
            if canon_k in _FLOAT_RETAINING_FIELDS:
                local_Explicit[canon_k] = float(v_al)
            elif canon_k in _OPT_FLOAT_RETAINING_FIELDS:
                local_Explicit[canon_k] = float(v_al)
            else:
                local_Explicit[canon_k] = str(v_al)
        return check_retaining_wall_stability(**local_Explicit)

    if gamma_g_favorable > 1.0 + 1e-9:
        raise ValueError(
            f"gamma_g_favorable ({gamma_g_favorable}) must not exceed 1.0 per JTG D30-2015 Table 5.4.2-1 "
            "(favorable permanent gravity cannot be amplified)"
        )
    if gamma_g_favorable <= 0.0 or gamma_g_earth_unfavorable < 1.0 or gamma_q_unfavorable < 1.0 or gamma_0 <= 0.0:
        raise ValueError("invalid partial factors for retaining wall stability verification")
    if psi_q_favorable_heel < 0.0 or psi_q_favorable_heel > 1.0:
        raise ValueError("psi_q_favorable_heel must be within [0, 1]")
    if min_sliding_kc <= 0.0 or min_overturning_k0 <= 0.0:
        raise ValueError("min_sliding_kc and min_overturning_k0 must be > 0")
    if seismic_kh < 0.0:
        raise ValueError("seismic_kh must be >= 0")
    if water_table_height_m is not None and water_table_height_m < 0.0:
        raise ValueError("water_table_height_m must be >= 0")
    if groundwater_depth_m is not None and groundwater_depth_m < 0.0:
        raise ValueError("groundwater_depth_m must be >= 0")
    if passive_earth_pressure_coeff is not None and passive_earth_pressure_coeff < 0.0:
        raise ValueError("passive_earth_pressure_coeff must be >= 0")

    h_m = _length_to_m(wall_height_m, length_unit)
    b_top = _length_to_m(top_width_m, length_unit)
    b_base = _length_to_m(base_width_m, length_unit)
    b_toe = _length_to_m(toe_projection_m, length_unit)
    b_heel = _length_to_m(heel_projection_m, length_unit)
    h_slab = _length_to_m(base_slab_thick_m, length_unit)
    fa_kpa = _pressure_to_kpa(allowable_bearing_fa_kpa, bearing_unit)

    if h_m <= 0.0 or b_top <= 0.0 or b_base <= 0.0 or base_friction_mu <= 0.0 or fa_kpa <= 0.0:
        raise ValueError("wall dimensions (height, top_width, base_width), friction mu, and bearing fa must be > 0")
    if b_toe < 0.0 or b_heel < 0.0 or h_slab < 0.0 or h_slab >= h_m:
        raise ValueError("invalid toe/heel/base_slab dimensions")
    if abs(wall_back_alpha_deg) > 35.0:
        raise ValueError(f"wall_back_alpha_deg must be within [-35, 35], got {wall_back_alpha_deg}")

    alpha0_rad = math.atan(base_tilt_tan_alpha0)
    cos_a0 = math.cos(alpha0_rad)
    sin_a0 = math.sin(alpha0_rad)
    beta_rad = math.radians(backfill_slope_beta_deg)

    # Decompose wall cross-section about front bottom toe (0, 0), +x toward backfill heel, +y upward
    if h_slab > 0.0 and (b_toe > 0.0 or b_heel > 0.0):
        # Cantilever retaining wall: inclined base slab P0->P1->P2->P7 at `alpha0_rad` + vertical stem + sloped heel backfill
        b_stem_bot = b_base - b_toe - b_heel
        if b_stem_bot < b_top - 1e-6 or b_stem_bot <= 0.0 or b_base * cos_a0 < b_top - 1e-6:
            raise ValueError("base_width_m must accommodate toe_projection_m + stem + heel_projection_m")
        x_heel_pt = b_base * cos_a0
        y_heel_pt = -b_base * sin_a0
        p2_pt = (x_heel_pt + h_slab * sin_a0, y_heel_pt + h_slab * cos_a0)
        p7_pt = (h_slab * sin_a0, h_slab * cos_a0)
        s_back = min(b_base, max(b_base - b_heel, b_toe + b_top / max(cos_a0, 1e-6)))
        s_front = max(0.0, min(b_toe, s_back - b_top / max(cos_a0, 1e-6)))
        p3_pt = (s_back * cos_a0 + h_slab * sin_a0, -s_back * sin_a0 + h_slab * cos_a0)
        p6_pt = (s_front * cos_a0 + h_slab * sin_a0, -s_front * sin_a0 + h_slab * cos_a0)
        y_crest = y_heel_pt + h_m
        if y_crest <= max(p3_pt[1], p6_pt[1], 0.0) + 1e-6:
            raise ValueError("physically impossible base tilt: cantilever stem crest is not above base slab/toe")
        p4_pt = (p3_pt[0], y_crest)
        p5_pt = (p4_pt[0] - b_top, y_crest)
        raw_wall_vertices: list[tuple[float, float]] = [
            (0.0, 0.0),
            (x_heel_pt, y_heel_pt),
            p2_pt,
            p3_pt,
            p4_pt,
            p5_pt,
            p6_pt,
            p7_pt,
        ]
        wall_vertices = _dedup_polygon_vertices(raw_wall_vertices)
        a_wall, cx_wall, cy_wall = _polygon_area_and_centroid(wall_vertices)
        g_wall = wall_unit_weight_kn_m3 * a_wall
        m_wall_toe = g_wall * cx_wall

        # Virtual vertical back through heel slab top `p2_pt[0]` with sloped backfill wedge
        heel_horiz_run = max(0.0, p2_pt[0] - p4_pt[0])
        dh_heel_slope = heel_horiz_run * math.tan(beta_rad)
        y_vb_top = y_crest + dh_heel_slope
        h_virtual_back = y_vb_top - y_heel_pt
        if h_virtual_back <= h_slab + 1e-6 or y_vb_top < p2_pt[1] - 1e-6:
            raise ValueError(f"invalid sloped heel backfill height H'={h_virtual_back:.4f} m")
        if heel_horiz_run > 1e-6 and y_vb_top > p2_pt[1] + 1e-6:
            heel_soil_poly = [p3_pt, p2_pt, (p2_pt[0], y_vb_top), p4_pt]
            a_heel_total, cx_heel_soil, cy_heel_soil = _polygon_area_and_centroid(heel_soil_poly)
        else:
            heel_soil_poly = []
            a_heel_total, cx_heel_soil, cy_heel_soil = 0.0, p3_pt[0], 0.5 * (p3_pt[1] + y_crest)
        if water_table_height_m is not None:
            hw_heel_m = min(h_virtual_back, max(0.0, _length_to_m(water_table_height_m, length_unit)))
        elif groundwater_depth_m is not None:
            hw_heel_m = min(h_virtual_back, max(0.0, h_m - _length_to_m(groundwater_depth_m, length_unit)))
        else:
            hw_heel_m = 0.0
        if hw_heel_m > 1e-9 and len(heel_soil_poly) >= 3 and a_heel_total > 1e-9:
            y_wt_heel = y_heel_pt + hw_heel_m
            gamma_sub_heel = max(1.0, backfill_gamma_kn_m3 - 9.81)
            poly_dry = _clip_polygon_y_halfplane(heel_soil_poly, y_wt_heel, keep_above=True)
            poly_sub = _clip_polygon_y_halfplane(heel_soil_poly, y_wt_heel, keep_above=False)
            g_dry_h, m_dry_h, cy_dry_w = 0.0, 0.0, 0.0
            g_sub_h, m_sub_h, cy_sub_w = 0.0, 0.0, 0.0
            if len(poly_dry) >= 3:
                try:
                    a_d, cx_d, cy_d = _polygon_area_and_centroid(poly_dry)
                    g_dry_h = backfill_gamma_kn_m3 * a_d
                    m_dry_h = g_dry_h * cx_d
                    cy_dry_w = g_dry_h * cy_d
                except ValueError:
                    pass
            if len(poly_sub) >= 3:
                try:
                    a_s, cx_s, cy_s = _polygon_area_and_centroid(poly_sub)
                    g_sub_h = gamma_sub_heel * a_s
                    m_sub_h = g_sub_h * cx_s
                    cy_sub_w = g_sub_h * cy_s
                except ValueError:
                    pass
            if g_dry_h + g_sub_h > 1e-9:
                g_heel_soil = g_dry_h + g_sub_h
                m_heel_soil_toe = m_dry_h + m_sub_h
                cy_heel_soil = (cy_dry_w + cy_sub_w) / g_heel_soil
            else:
                g_heel_soil = backfill_gamma_kn_m3 * a_heel_total
                m_heel_soil_toe = g_heel_soil * cx_heel_soil
        else:
            g_heel_soil = backfill_gamma_kn_m3 * a_heel_total
            m_heel_soil_toe = g_heel_soil * cx_heel_soil
        eff_top_width_m = b_top
        x_ea_ref = p2_pt[0]
        heel_live_width_m = heel_horiz_run
        heel_live_x_m = 0.5 * (p4_pt[0] + p2_pt[0])
        wall_type = "cantilever"
        ep_method: Literal["coulomb", "rankine"] = "rankine" if wall_friction_delta_deg is None else earth_pressure_method
    else:
        # Gravity retaining wall: construct exact 4-vertex polygon with inclined wall back `wall_back_alpha_deg`
        # and inclined base `alpha0_rad` about front bottom toe (0, 0).
        if front_batter_slope is None and b_base < b_top - 1e-6:
            raise ValueError("gravity wall base_width_m must be >= top_width_m")
        alpha_rad = math.radians(wall_back_alpha_deg)
        x_heel_pt = b_base * cos_a0
        y_heel_pt = -b_base * sin_a0
        # Crest sits at y_top = y_heel_pt + h_m (so retained vertical height along wall back is h_m)
        y_crest = y_heel_pt + h_m
        if y_crest <= 1e-6:
            raise ValueError("physically impossible base tilt: wall crest is not above toe")
        x_tr = x_heel_pt + h_m * math.tan(alpha_rad)
        if x_tr <= 1e-6:
            raise ValueError(
                f"physically impossible overhanging wall geometry: back crest x_tr={x_tr:.4f} m <= 0 (overhangs past front toe)"
            )
        if front_batter_slope is not None:
            x_tl = float(front_batter_slope) * y_crest
            eff_top_width_m = x_tr - x_tl
            if eff_top_width_m <= 1e-6:
                raise ValueError(
                    f"physically impossible self-intersecting wall section: derived top width {eff_top_width_m:.4f} m <= 0"
                )
        else:
            eff_top_width_m = b_top
            x_tl = x_tr - eff_top_width_m

        wall_vertices = [
            (0.0, 0.0),
            (x_heel_pt, y_heel_pt),
            (x_tr, y_crest),
            (x_tl, y_crest),
        ]
        a_wall, cx_wall, cy_wall = _polygon_area_and_centroid(wall_vertices)
        g_wall = wall_unit_weight_kn_m3 * a_wall
        m_wall_toe = g_wall * cx_wall
        h_virtual_back = h_m
        g_heel_soil = 0.0
        m_heel_soil_toe = 0.0
        cy_heel_soil = cy_wall
        x_ea_ref = x_heel_pt
        heel_live_width_m = 0.0
        heel_live_x_m = 0.0
        wall_type = "gravity"
        ep_method = earth_pressure_method

    if water_table_height_m is not None:
        hw_m = min(h_virtual_back, max(0.0, _length_to_m(water_table_height_m, length_unit)))
    elif groundwater_depth_m is not None:
        hw_m = min(h_virtual_back, max(0.0, h_m - _length_to_m(groundwater_depth_m, length_unit)))
    else:
        hw_m = 0.0

    ep = compute_coulomb_active_earth_pressure(
        wall_height_m=h_virtual_back,
        length_unit="m",
        backfill_gamma_kn_m3=backfill_gamma_kn_m3,
        backfill_phi_deg=backfill_phi_deg,
        wall_back_alpha_deg=0.0 if wall_type == "cantilever" else wall_back_alpha_deg,
        wall_friction_delta_deg=0.0 if (wall_type == "cantilever" and ep_method == "rankine") else wall_friction_delta_deg,
        backfill_slope_beta_deg=backfill_slope_beta_deg,
        vehicle_surcharge_q=vehicle_surcharge_q,
        surcharge_unit=surcharge_unit,
        method=ep_method,
        submerged_height_m=hw_m,
        seismic_kh=seismic_kh,
    )

    eax_g = float(ep["eax_soil_kn_m"])
    eay_g = float(ep["eay_soil_kn_m"])
    eax_q = float(ep["eax_surcharge_kn_m"])
    eay_q = float(ep["eay_surcharge_kn_m"])
    z_g = float(ep["lever_arm_soil_m"])
    z_q = float(ep["lever_arm_surcharge_m"])

    # Exact point of application (x_ea, y_ea) on the inclined wall back / virtual vertical back
    alpha_back_rad = 0.0 if wall_type == "cantilever" else math.radians(wall_back_alpha_deg)
    x_ea_g = x_ea_ref + z_g * math.tan(alpha_back_rad)
    y_ea_g = y_heel_pt + z_g
    x_ea_q = x_ea_ref + z_q * math.tan(alpha_back_rad)
    y_ea_q = y_heel_pt + z_q
    if x_ea_g <= 0.0 or x_ea_q <= 0.0:
        raise ValueError("physically impossible wall back: earth thrust application point lies ahead of front toe")

    # Optional live surcharge vertical weight over cantilever heel (excluded when psi_q_favorable_heel == 0)
    q_heel_live = (float(ep["equivalent_surcharge_kpa"]) * heel_live_width_m) if wall_type == "cantilever" else 0.0
    m_heel_live_toe = q_heel_live * heel_live_x_m

    # Split vertical thrust components strictly into favorable downward (>= 0) vs unfavorable upward lift (< 0)
    eay_g_fav = max(0.0, eay_g)
    eay_g_unfav = min(0.0, eay_g)
    eay_q_fav = max(0.0, eay_q)
    eay_q_unfav = min(0.0, eay_q)

    # JTG D30-2015 §5.4.4 & §5.4.5 ULS resistance partial factors calibrated with Table 5.4.2-1
    min_unfav_factor = gamma_0 * min(gamma_g_earth_unfavorable, gamma_q_unfavorable)
    eff_gamma_r_slide = (
        float(gamma_r_sliding)
        if gamma_r_sliding is not None
        else max(1.0, (min_sliding_kc * gamma_g_favorable) / min_unfav_factor)
    )
    eff_gamma_r_overturn = (
        float(gamma_r_overturn)
        if gamma_r_overturn is not None
        else max(1.0, (min_overturning_k0 * gamma_g_favorable) / min_unfav_factor)
    )
    if eff_gamma_r_slide <= 0.0 or eff_gamma_r_overturn <= 0.0:
        raise ValueError("gamma_r_sliding and gamma_r_overturn must be > 0")

    # Optional hydrostatic water table behind wall, horizontal seismic inertia, and passive toe resistance
    pw_horiz = 0.5 * 9.81 * (hw_m**2) if hw_m > 1e-9 else 0.0
    y_arm_pw = max(0.0, y_heel_pt + hw_m / 3.0) if hw_m > 1e-9 else 0.0
    u_uplift = 0.5 * 9.81 * hw_m * b_base if hw_m > 1e-9 else 0.0
    x_uplift = (2.0 / 3.0) * b_base if hw_m > 1e-9 else 0.0

    y_cg_grav = (
        (g_wall * cy_wall + g_heel_soil * cy_heel_soil)
        / max(g_wall + g_heel_soil, 1e-6)
    )
    f_seismic_h = float(seismic_kh) * (g_wall + g_heel_soil) if seismic_kh > 1e-12 else 0.0
    y_arm_seis = max(0.0, y_cg_grav)

    if passive_earth_pressure_coeff is not None and passive_earth_pressure_coeff > 0.0 and passive_depth_m is not None:
        d_pass_m = max(0.0, _length_to_m(passive_depth_m, length_unit))
        ep_passive = 0.5 * backfill_gamma_kn_m3 * (d_pass_m**2) * float(passive_earth_pressure_coeff)
    else:
        ep_passive = 0.0

    # 1. Characteristic Anti-Sliding Stability Kc (JTG D30-2015 §5.4.4, inclined base tilt tan_alpha0)
    # Note: upward live surcharge lift `eay_q_unfav < 0` is UNFAVORABLE and MUST NOT be zeroed by `psi_q_favorable_heel`!
    v_stab_char = g_wall + g_heel_soil - u_uplift + eay_g + eay_q_unfav + psi_q_favorable_heel * (q_heel_live + eay_q_fav)
    h_drive_char = eax_g + eax_q + pw_horiz + f_seismic_h
    n_base_char = v_stab_char * cos_a0 + h_drive_char * sin_a0
    t_drive_char = max(1e-6, h_drive_char * cos_a0 - v_stab_char * sin_a0)
    kc = (base_friction_mu * n_base_char + ep_passive * cos_a0) / t_drive_char if n_base_char > 0.0 else 0.0
    sliding_char_passed = (n_base_char > 0.0) and (kc >= min_sliding_kc - 1e-9)

    # ULS Partial-Factor Sliding Check (JTG D30-2015 §5.4.4):
    # - Upward lift `eay_g_unfav < 0` and `eay_q_unfav < 0` use unfavorable partial factors (1.4);
    # - On reverse-sloped bases (`sin_a0 > 0`), horizontal thrust into normal force `+H * sin_a0` is FAVORABLE
    #   and MUST NEVER be amplified by 1.4!
    v_fav_uls = gamma_g_favorable * (g_wall + g_heel_soil + eay_g_fav) + psi_q_favorable_heel * (q_heel_live + eay_q_fav)
    v_unfav_uls = gamma_0 * (gamma_g_earth_unfavorable * (eay_g_unfav - u_uplift) + gamma_q_unfavorable * eay_q_unfav)
    v_net_uls = v_fav_uls + v_unfav_uls
    h_unfav_uls = gamma_0 * (
        gamma_g_earth_unfavorable * (eax_g + pw_horiz + f_seismic_h) + gamma_q_unfavorable * eax_q
    )
    h_fav_uls = gamma_g_favorable * eax_g + psi_q_favorable_heel * eax_q

    if sin_a0 >= 0.0:
        n_base_uls = v_net_uls * cos_a0 + h_fav_uls * sin_a0
        t_drive_uls = max(1e-6, h_unfav_uls * cos_a0 - v_net_uls * sin_a0)
    else:
        # Forward-sloped base (`sin_a0 < 0`): `H * sin_a0 < 0` reduces normal force (unfavorable),
        # while `-V * sin_a0 > 0` increases downhill sliding shear!
        v_downhill_unfav = (
            gamma_0 * gamma_g_earth_unfavorable * (g_wall + g_heel_soil + eay_g_fav)
            + gamma_0 * gamma_q_unfavorable * (q_heel_live + eay_q_fav)
            + gamma_g_favorable * (eay_g_unfav - u_uplift + eay_q_unfav)
        )
        n_base_uls = v_net_uls * cos_a0 + h_unfav_uls * sin_a0
        t_drive_uls = max(1e-6, h_unfav_uls * cos_a0 - v_downhill_unfav * sin_a0)

    sliding_uls_resist = (base_friction_mu * n_base_uls + gamma_g_favorable * ep_passive * cos_a0) / eff_gamma_r_slide
    sliding_uls_passed = (n_base_uls > 0.0) and (sliding_uls_resist >= t_drive_uls - 1e-9)

    # 2. Anti-Overturning Stability K0 about front toe (0, 0) (JTG D30-2015 §5.4.5)
    y_arm_g = max(0.0, y_ea_g)
    y_arm_q = max(0.0, y_ea_q)
    m_stab_char = (
        m_wall_toe
        + m_heel_soil_toe
        + eay_g_fav * x_ea_g
        + eax_g * max(0.0, -y_ea_g)
        + psi_q_favorable_heel * (m_heel_live_toe + eay_q_fav * x_ea_q + eax_q * max(0.0, -y_ea_q))
    )
    m_overturn_char = (
        eax_g * y_arm_g
        + eax_q * y_arm_q
        + pw_horiz * y_arm_pw
        + f_seismic_h * y_arm_seis
        + u_uplift * x_uplift
        + abs(eay_g_unfav) * x_ea_g
        + abs(eay_q_unfav) * x_ea_q
    )
    k0 = m_stab_char / max(m_overturn_char, 1e-6)
    overturning_char_passed = k0 >= min_overturning_k0 - 1e-9

    # ULS Anti-Overturning: upward lift `eay_q_unfav < 0` amplified by `gamma_q_unfavorable` and resistance divided by `gamma_r_overturn`
    m_stab_uls_raw = (
        gamma_g_favorable * (m_wall_toe + m_heel_soil_toe + eay_g_fav * x_ea_g + eax_g * max(0.0, -y_ea_g))
        + psi_q_favorable_heel * (m_heel_live_toe + eay_q_fav * x_ea_q + eax_q * max(0.0, -y_ea_q))
    )
    m_stab_uls = m_stab_uls_raw / eff_gamma_r_overturn
    m_overturn_uls = gamma_0 * (
        gamma_g_earth_unfavorable
        * (eax_g * y_arm_g + pw_horiz * y_arm_pw + f_seismic_h * y_arm_seis + u_uplift * x_uplift + abs(eay_g_unfav) * x_ea_g)
        + gamma_q_unfavorable * (eax_q * y_arm_q + abs(eay_q_unfav) * x_ea_q)
    )
    overturning_uls_passed = m_stab_uls >= m_overturn_uls - 1e-9

    # 3. Inclined-Base Normal Resultant Projection, Eccentricity & Bearing Stress (JTG D30-2015 §5.4.6 / JTG 3363-2019 §4.2)
    v_serv = g_wall + g_heel_soil + q_heel_live - u_uplift + eay_g + eay_q
    h_serv = eax_g + eax_q + pw_horiz + f_seismic_h
    n_serv_base = v_serv * cos_a0 + h_serv * sin_a0
    m_net_toe = (
        (m_wall_toe + m_heel_soil_toe + m_heel_live_toe + eay_g * x_ea_g + eay_q * x_ea_q - u_uplift * x_uplift)
        - (eax_g * y_ea_g + eax_q * y_ea_q + pw_horiz * y_arm_pw + f_seismic_h * y_arm_seis)
    )
    s_res = m_net_toe / max(n_serv_base, 1e-6) if n_serv_base > 1e-6 else -1.0
    ecc_m = 0.5 * b_base - s_res
    e_limit_m = (b_base / 6.0) if foundation_type == "soil" else (b_base / 4.0)
    ecc_passed = (n_serv_base > 1e-6) and (0.0 < s_res < b_base) and (abs(ecc_m) <= e_limit_m + 1e-9)

    if n_serv_base <= 1e-6 or s_res <= 1e-6:
        p_max_kpa = float("inf")
        p_min_kpa = -float("inf")
    elif abs(ecc_m) <= b_base / 6.0 + 1e-9:
        p_max_kpa = (n_serv_base / b_base) * (1.0 + 6.0 * abs(ecc_m) / b_base)
        p_min_kpa = (n_serv_base / b_base) * (1.0 - 6.0 * abs(ecc_m) / b_base)
    else:
        c_edge = min(s_res, b_base - s_res)
        p_max_kpa = (2.0 * n_serv_base) / max(3.0 * c_edge, 1e-6) if c_edge > 1e-6 else float("inf")
        p_min_kpa = 0.0

    bearing_passed = ecc_passed and (p_max_kpa <= 1.20 * fa_kpa + 1e-6) and (0.5 * (p_max_kpa + max(0.0, p_min_kpa)) <= fa_kpa + 1e-6)
    sliding_passed = sliding_char_passed and sliding_uls_passed
    overturning_passed = overturning_char_passed and overturning_uls_passed
    all_passed = sliding_passed and overturning_passed and bearing_passed

    return {
        "code": "JTG D30-2015",
        "wall_type": wall_type,
        "status": "passed" if all_passed else "failed",
        "passed": bool(all_passed),
        "overall_passed": bool(all_passed),
        "section_geometry": {
            "vertices_m": [(round(vx, 4), round(vy, 4)) for vx, vy in wall_vertices],
            "area_m2": round(a_wall, 4),
            "centroid_x_m": round(cx_wall, 4),
            "centroid_y_m": round(cy_wall, 4),
            "effective_top_width_m": round(eff_top_width_m, 4),
            "virtual_back_height_m": round(h_virtual_back, 4),
        },
        "partial_factors": {
            "gamma_0": gamma_0,
            "gamma_g_favorable": gamma_g_favorable,
            "gamma_g_earth_unfavorable": gamma_g_earth_unfavorable,
            "gamma_q_unfavorable": gamma_q_unfavorable,
            "psi_q_favorable_heel": psi_q_favorable_heel,
            "gamma_r_sliding": round(eff_gamma_r_slide, 6),
            "gamma_r_overturn": round(eff_gamma_r_overturn, 6),
        },
        "loads_kn_per_m": {
            "wall_self_weight_kn_m": round(g_wall, 3),
            "heel_soil_weight_kn_m": round(g_heel_soil, 3),
            "eax_soil_kn_m": round(eax_g, 3),
            "eay_soil_kn_m": round(eay_g, 3),
            "eax_surcharge_kn_m": round(eax_q, 3),
            "eay_surcharge_kn_m": round(eay_q, 3),
            "normal_base_char_kn_m": round(n_base_char, 3),
            "normal_base_uls_kn_m": round(n_base_uls, 3),
            "normal_base_service_kn_m": round(n_serv_base, 3),
        },
        "earth_pressure": ep,
        "sliding_check": {
            "kc_factor": round(kc, 4),
            "required_kc": round(min_sliding_kc, 3),
            "uls_resisting_kn_m": round(sliding_uls_resist, 3),
            "uls_driving_kn_m": round(t_drive_uls, 3),
            "characteristic_passed": bool(sliding_char_passed),
            "uls_partial_factor_passed": bool(sliding_uls_passed),
            "passed": bool(sliding_passed),
        },
        "overturning_check": {
            "k0_factor": round(k0, 4),
            "required_k0": round(min_overturning_k0, 3),
            "stabilizing_moment_knm_m": round(m_stab_char, 3),
            "overturning_moment_knm_m": round(m_overturn_char, 3),
            "uls_stabilizing_moment_knm_m": round(m_stab_uls, 3),
            "uls_overturning_moment_knm_m": round(m_overturn_uls, 3),
            "characteristic_passed": bool(overturning_char_passed),
            "uls_partial_factor_passed": bool(overturning_uls_passed),
            "passed": bool(overturning_passed),
        },
        "bearing_check": {
            "foundation_type": foundation_type,
            "eccentricity_m": round(ecc_m, 4),
            "allowable_eccentricity_m": round(e_limit_m, 4),
            "p_max_kpa": round(p_max_kpa, 2) if math.isfinite(p_max_kpa) else None,
            "p_min_kpa": round(p_min_kpa, 2) if math.isfinite(p_min_kpa) else None,
            "allowable_fa_kpa": round(fa_kpa, 2),
            "eccentricity_passed": bool(ecc_passed),
            "passed": bool(bearing_passed),
        },
    }


def compute_subgrade_earthwork(
    sections: Sequence[Mapping[str, Any]],
    *,
    length_unit: str = "m",
    area_unit: str = "m2",
    compaction_shrinkage_factor: float = 1.08,
    method: Literal["prismoidal", "average_end_area"] = "prismoidal",
) -> dict[str, Any]:
    """Compute roadbed cut/fill earthwork volumes across ordered highway stations (`m3`)."""
    if len(sections) < 2:
        raise ValueError("at least 2 cross-sections are required to compute earthwork volumes")
    if not math.isfinite(compaction_shrinkage_factor) or compaction_shrinkage_factor <= 0.0:
        raise ValueError("compaction_shrinkage_factor must be finite and > 0")
    a_u = str(area_unit).strip().lower()
    area_scale = 1.0 if a_u == "m2" else (1e-4 if a_u == "cm2" else (1e-6 if a_u == "mm2" else -1.0))
    if area_scale < 0.0:
        raise ValueError(f"unsupported area_unit {area_unit!r}; expected 'm2', 'cm2', or 'mm2'")
    m_norm = str(method).strip().lower()
    if m_norm not in {"prismoidal", "average_end_area"}:
        raise ValueError(f"method must be 'prismoidal' or 'average_end_area', got {method!r}")

    raw_parsed: list[dict[str, float]] = []
    for s in sections:
        sta_m = _length_to_m(float(s["station"]), str(s.get("station_unit", length_unit)))
        f_raw = float(s.get("fill_area", 0.0)) * area_scale
        c_raw = float(s.get("cut_area", 0.0)) * area_scale
        if not (math.isfinite(sta_m) and math.isfinite(f_raw) and math.isfinite(c_raw)):
            raise ValueError(f"earthwork station and areas must be finite numbers: {s!r}")
        raw_parsed.append({"station_m": sta_m, "fill_m2": max(0.0, f_raw), "cut_m2": max(0.0, c_raw)})
    parsed = sorted(raw_parsed, key=lambda x: x["station_m"])

    segments: list[dict[str, float]] = []
    total_fill_m3 = 0.0
    total_cut_m3 = 0.0
    for i in range(len(parsed) - 1):
        s0, s1 = parsed[i], parsed[i + 1]
        length_m = s1["station_m"] - s0["station_m"]
        if length_m < 0.0:
            raise ValueError("station sequence must be non-decreasing")
        a_f0, a_f1 = s0["fill_m2"], s1["fill_m2"]
        a_c0, a_c1 = s0["cut_m2"], s1["cut_m2"]
        is_cut_to_fill = a_c0 > 1e-9 and a_c1 <= 1e-9 and a_f0 <= 1e-9 and a_f1 > 1e-9
        is_fill_to_cut = a_f0 > 1e-9 and a_f1 <= 1e-9 and a_c0 <= 1e-9 and a_c1 > 1e-9
        if length_m > 1e-9 and (is_cut_to_fill or is_fill_to_cut):
            if m_norm == "prismoidal":
                if is_cut_to_fill:
                    r0, r1 = math.sqrt(a_c0), math.sqrt(a_f1)
                    l0 = length_m * r0 / (r0 + r1)
                    l1 = length_m - l0
                    v_cut_sub = (l0 / 3.0) * a_c0
                    v_fill_sub = (l1 / 3.0) * a_f1
                else:
                    r0, r1 = math.sqrt(a_f0), math.sqrt(a_c1)
                    l0 = length_m * r0 / (r0 + r1)
                    l1 = length_m - l0
                    v_fill_sub = (l0 / 3.0) * a_f0
                    v_cut_sub = (l1 / 3.0) * a_c1
            else:
                if is_cut_to_fill:
                    l0 = length_m * a_c0 / (a_c0 + a_f1)
                    l1 = length_m - l0
                    v_cut_sub = 0.5 * a_c0 * l0
                    v_fill_sub = 0.5 * a_f1 * l1
                else:
                    l0 = length_m * a_f0 / (a_f0 + a_c1)
                    l1 = length_m - l0
                    v_fill_sub = 0.5 * a_f0 * l0
                    v_cut_sub = 0.5 * a_c1 * l1
            z_sta = s0["station_m"] + l0
            total_cut_m3 += v_cut_sub
            total_fill_m3 += v_fill_sub
            if is_cut_to_fill:
                segments.append(
                    {
                        "start_station_m": round(s0["station_m"], 3),
                        "end_station_m": round(z_sta, 3),
                        "length_m": round(l0, 3),
                        "fill_volume_m3": 0.0,
                        "cut_volume_m3": round(v_cut_sub, 3),
                    }
                )
                segments.append(
                    {
                        "start_station_m": round(z_sta, 3),
                        "end_station_m": round(s1["station_m"], 3),
                        "length_m": round(l1, 3),
                        "fill_volume_m3": round(v_fill_sub, 3),
                        "cut_volume_m3": 0.0,
                    }
                )
            else:
                segments.append(
                    {
                        "start_station_m": round(s0["station_m"], 3),
                        "end_station_m": round(z_sta, 3),
                        "length_m": round(l0, 3),
                        "fill_volume_m3": round(v_fill_sub, 3),
                        "cut_volume_m3": 0.0,
                    }
                )
                segments.append(
                    {
                        "start_station_m": round(z_sta, 3),
                        "end_station_m": round(s1["station_m"], 3),
                        "length_m": round(l1, 3),
                        "fill_volume_m3": 0.0,
                        "cut_volume_m3": round(v_cut_sub, 3),
                    }
                )
            continue
        if m_norm == "prismoidal":
            v_fill = (length_m / 3.0) * (a_f0 + a_f1 + math.sqrt(a_f0 * a_f1))
            v_cut = (length_m / 3.0) * (a_c0 + a_c1 + math.sqrt(a_c0 * a_c1))
        else:
            v_fill = 0.5 * (a_f0 + a_f1) * length_m
            v_cut = 0.5 * (a_c0 + a_c1) * length_m
        total_fill_m3 += v_fill
        total_cut_m3 += v_cut
        segments.append(
            {
                "start_station_m": round(s0["station_m"], 3),
                "end_station_m": round(s1["station_m"], 3),
                "length_m": round(length_m, 3),
                "fill_volume_m3": round(v_fill, 3),
                "cut_volume_m3": round(v_cut, 3),
            }
        )

    required_borrow_or_spoil_m3 = total_cut_m3 - compaction_shrinkage_factor * total_fill_m3
    return {
        "method": m_norm,
        "total_length_m": round(parsed[-1]["station_m"] - parsed[0]["station_m"], 3),
        "total_fill_geom_m3": round(total_fill_m3, 3),
        "total_fill_natural_equiv_m3": round(compaction_shrinkage_factor * total_fill_m3, 3),
        "total_cut_natural_m3": round(total_cut_m3, 3),
        "net_cut_minus_adjusted_fill_m3": round(required_borrow_or_spoil_m3, 3),
        "segments": segments,
    }


def draft_retaining_wall_section_dxf(
    params: Mapping[str, Any] | Path | str,
    output_dxf: Path | str | Mapping[str, Any] | None = None,
    **extra_params: Any,
) -> dict[str, Any]:
    """Generate a parametric JTG D30-2015 gravity or cantilever retaining wall cross-section DXF (1:1 mm).

    Draws:
    - True wall cross-section contour (`OUTLINE`) + masonry/concrete `HATCH`;
    - Sloped retained backfill surface line (`BACKFILL`, `backfill_slope_beta_deg`) & front ground line;
    - Inclined PVC weep holes (`Φ100 PVC泄水孔 i=4%`) & graded gravel inverted filter layer (`DRAINAGE`, `反滤层`);
    - C15 foundation cushion & associative `DIMENSION` annotations (`H`, `B`, `b_top`, plus `b_toe`/`b_heel`/`h_slab`);
    - GB/T A3 sheet frame, title block, and JTG D30-2015 stability verification summary (`Kc`, `K0`, `p_max`).
    """
    if isinstance(params, (str, Path)):
        out_path = Path(params)
        if output_dxf is not None and not isinstance(output_dxf, Mapping):
            raise TypeError("when first argument is output_dxf path, second argument must be a Mapping or None")
        eff_params: dict[str, Any] = dict(output_dxf or {})
    elif isinstance(params, Mapping):
        if output_dxf is None or isinstance(output_dxf, Mapping):
            raise TypeError("output_dxf path is required when first argument is params Mapping")
        out_path = Path(output_dxf)
        eff_params = dict(params)
    else:
        raise TypeError(f"unsupported first argument type for draft_retaining_wall_section_dxf: {type(params).__name__}")
    if extra_params:
        eff_params.update(extra_params)

    if out_path.suffix.lower() != ".dxf":
        out_path = out_path / "retaining_wall_section.dxf"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    stab_kwargs = _build_retaining_wall_stability_kwargs(eff_params)
    unit = str(stab_kwargs["length_unit"])
    stability = check_retaining_wall_stability(**stab_kwargs)

    wall_type = str(stability["wall_type"])
    verts_mm = [(vx * 1000.0, vy * 1000.0) for vx, vy in stability["section_geometry"]["vertices_m"]]
    h_mm = _length_to_m(float(stab_kwargs["wall_height_m"]), unit) * 1000.0
    b_base_mm = _length_to_m(float(stab_kwargs["base_width_m"]), unit) * 1000.0
    b_top_mm = float(stability["section_geometry"]["effective_top_width_m"]) * 1000.0
    b_toe_mm = _length_to_m(float(stab_kwargs["toe_projection_m"]), unit) * 1000.0
    b_heel_mm = _length_to_m(float(stab_kwargs["heel_projection_m"]), unit) * 1000.0
    h_slab_mm = _length_to_m(float(stab_kwargs["base_slab_thick_m"]), unit) * 1000.0
    beta_deg = float(stab_kwargs["backfill_slope_beta_deg"])
    beta_rad = math.radians(beta_deg)

    def _opt_len_to_mm(key_m: str, key_mm: str, default_mm: float) -> float:
        if key_mm in eff_params and eff_params[key_mm] is not None:
            return float(eff_params[key_mm])
        if key_m in eff_params and eff_params[key_m] is not None:
            return _length_to_m(float(eff_params[key_m]), unit) * 1000.0
        return default_mm

    filter_thick_mm = _opt_len_to_mm("filter_thick_m", "filter_thick_mm", 300.0)
    cushion_thick_mm = _opt_len_to_mm("cushion_thick_m", "cushion_thick_mm", 150.0)
    embedment_mm = _opt_len_to_mm("embedment_depth_m", "embedment_depth_mm", 800.0)
    weep_dia_mm = float(eff_params.get("weep_hole_dia_mm", 100.0))
    weep_slope = float(eff_params.get("weep_hole_slope", 0.04))
    weep_spacing_mm = max(600.0, _opt_len_to_mm("weep_hole_vertical_spacing_m", "weep_hole_vertical_spacing_mm", 1500.0))
    title = str(eff_params.get("title", "重力式挡土墙标准横断面图" if wall_type == "gravity" else "悬臂式挡土墙标准横断面图"))
    drawing_no = str(eff_params.get("drawing_no", "LJ-DW-01"))

    doc = ezdxf.new("R2018", setup=True)
    doc.header["$INSUNITS"] = 4  # mm
    if "RW_ZH" not in doc.styles:
        doc.styles.add("RW_ZH", font="SimSun.ttf")

    layer_defs = (
        ("FRAME", 7, 50),
        ("OUTLINE", 7, 50),
        ("HATCH", 8, 18),
        ("BACKFILL", 3, 25),
        ("DRAINAGE", 4, 25),
        ("DIM", 2, 25),
        ("TEXT", 7, 25),
    )
    for lname, col, lw in layer_defs:
        if lname not in doc.layers:
            doc.layers.add(lname, color=col, lineweight=lw)

    msp = doc.modelspace()

    # 1. Wall contour + concrete/masonry hatch
    msp.add_lwpolyline(verts_mm, close=True, dxfattribs={"layer": "OUTLINE"})
    wall_hatch = msp.add_hatch(color=256, dxfattribs={"layer": "HATCH"})
    wall_hatch.set_pattern_fill("ANSI31", color=256, scale=max(8.0, h_mm / 180.0))
    wall_hatch.paths.add_polyline_path(verts_mm, is_closed=True)

    # 2. Foundation cushion beneath base (offset along normal to base segment P0->P1)
    p0_mm, p1_mm = verts_mm[0], verts_mm[1]
    base_dx = p1_mm[0] - p0_mm[0]
    base_dy = p1_mm[1] - p0_mm[1]
    base_len = max(1.0, math.hypot(base_dx, base_dy))
    tx_u, ty_u = base_dx / base_len, base_dy / base_len
    nx_down, ny_down = ty_u, -tx_u  # downward normal into foundation
    c_ext = 100.0
    c0 = (p0_mm[0] - c_ext * tx_u, p0_mm[1] - c_ext * ty_u)
    c1 = (p1_mm[0] + c_ext * tx_u, p1_mm[1] + c_ext * ty_u)
    c2 = (c1[0] + cushion_thick_mm * nx_down, c1[1] + cushion_thick_mm * ny_down)
    c3 = (c0[0] + cushion_thick_mm * nx_down, c0[1] + cushion_thick_mm * ny_down)
    msp.add_lwpolyline([c0, c1, c2, c3], close=True, dxfattribs={"layer": "OUTLINE"})

    # 3. Identify wall stem/back segment for inverted filter layer, weep holes & backfill slope
    if wall_type == "cantilever":
        a0_rad = math.atan(float(stab_kwargs["base_tilt_tan_alpha0"]))
        c_a0, s_a0 = math.cos(a0_rad), math.sin(a0_rad)
        s_back_mm = min(b_base_mm, max(b_base_mm - b_heel_mm, b_toe_mm + b_top_mm / max(c_a0, 1e-6)))
        s_front_mm = max(0.0, min(b_toe_mm, s_back_mm - b_top_mm / max(c_a0, 1e-6)))
        back_bot = (s_back_mm * c_a0 + h_slab_mm * s_a0, -s_back_mm * s_a0 + h_slab_mm * c_a0)
        front_bot = (s_front_mm * c_a0 + h_slab_mm * s_a0, -s_front_mm * s_a0 + h_slab_mm * c_a0)
        y_crest_mm = p1_mm[1] + h_mm
        back_top = (back_bot[0], y_crest_mm)
        front_top = (back_top[0] - b_top_mm, y_crest_mm)
        crest_left = front_top
        crest_right = back_top
    else:
        back_bot = verts_mm[1]
        back_top = verts_mm[2]
        front_bot = verts_mm[0]
        front_top = verts_mm[3]
        crest_left = verts_mm[3]
        crest_right = verts_mm[2]

    # Front ground line (at embedment_mm above toe)
    y_ground_front = min(front_bot[1] + embedment_mm, front_top[1] - 400.0)
    t_gf = (y_ground_front - front_bot[1]) / max(1.0, front_top[1] - front_bot[1])
    x_ground_front = front_bot[0] + t_gf * (front_top[0] - front_bot[0])
    msp.add_line(
        (x_ground_front - 1400.0, y_ground_front),
        (x_ground_front, y_ground_front),
        dxfattribs={"layer": "BACKFILL"},
    )

    # Sloped retained backfill surface line (`backfill_slope_beta_deg`)
    backfill_run_mm = max(2200.0, b_heel_mm + 1800.0)
    bf_end = (
        crest_right[0] + backfill_run_mm,
        crest_right[1] + backfill_run_mm * math.tan(beta_rad),
    )
    msp.add_line(crest_right, bf_end, dxfattribs={"layer": "BACKFILL"})

    # 4. Continuous graded gravel inverted filter layer (`反滤层`) behind wall back
    y_filter_bot = max(back_bot[1] + 250.0, y_ground_front + 150.0)
    y_filter_top = back_top[1] - 350.0
    if y_filter_top > y_filter_bot + 200.0:
        def _x_on_seg(pa: tuple[float, float], pb: tuple[float, float], y_q: float) -> float:
            frac = (y_q - pa[1]) / max(1.0, pb[1] - pa[1])
            return pa[0] + frac * (pb[0] - pa[0])

        xf_b0 = _x_on_seg(back_bot, back_top, y_filter_bot)
        xf_t0 = _x_on_seg(back_bot, back_top, y_filter_top)
        filter_poly = [
            (xf_b0, y_filter_bot),
            (xf_b0 + filter_thick_mm, y_filter_bot),
            (xf_t0 + filter_thick_mm, y_filter_top),
            (xf_t0, y_filter_top),
        ]
        msp.add_lwpolyline(filter_poly, close=True, dxfattribs={"layer": "DRAINAGE"})
        flt_hatch = msp.add_hatch(color=256, dxfattribs={"layer": "HATCH"})
        flt_hatch.set_pattern_fill("CROSS", color=256, scale=max(6.0, h_mm / 220.0))
        flt_hatch.paths.add_polyline_path(filter_poly, is_closed=True)
    else:
        filter_poly = []

    # 5. Inclined PVC weep holes (`泄水孔`, slope `weep_slope` downward from back to front)
    weep_elevs_mm: list[float] = []
    y_w = max(back_bot[1] + 350.0, y_ground_front + 300.0)
    while y_w <= back_top[1] - 500.0 + 1e-6:
        weep_elevs_mm.append(y_w)
        y_w += weep_spacing_mm
    if not weep_elevs_mm and back_top[1] - back_bot[1] > 600.0:
        weep_elevs_mm.append(0.5 * (back_bot[1] + back_top[1]))

    for y_in in weep_elevs_mm:
        frac_b = (y_in - back_bot[1]) / max(1.0, back_top[1] - back_bot[1])
        x_in = back_bot[0] + frac_b * (back_top[0] - back_bot[0])
        frac_f_est = (y_in - front_bot[1]) / max(1.0, front_top[1] - front_bot[1])
        x_out_est = front_bot[0] + frac_f_est * (front_top[0] - front_bot[0])
        dy_drop = max(20.0, abs(x_in - x_out_est) * weep_slope)
        y_out = y_in - dy_drop
        frac_f = (y_out - front_bot[1]) / max(1.0, front_top[1] - front_bot[1])
        x_out = front_bot[0] + frac_f * (front_top[0] - front_bot[0])
        # Double-line conduit of diameter `weep_dia_mm`
        for sign_r in (-0.5, 0.5):
            msp.add_line(
                (x_out, y_out + sign_r * weep_dia_mm),
                (x_in, y_in + sign_r * weep_dia_mm),
                dxfattribs={"layer": "DRAINAGE"},
            )
        # Centerline of weep hole
        msp.add_line((x_out - 40.0, y_out), (x_in + 40.0, y_in), dxfattribs={"layer": "DRAINAGE"})

    # 6. Associative DIMENSION annotations (true 1:1 mm)
    txt_h = max(90.0, round(h_mm * 0.024, 1))
    dim_override = {"dimtxt": txt_h, "dimasz": txt_h * 0.85, "dimexo": 40.0, "dimexe": 60.0, "dimdec": 0}

    min_vx = min(p[0] for p in verts_mm)
    max_vx = max(p[0] for p in verts_mm)
    min_vy = min(p[1] for p in verts_mm)
    max_vy = max(p[1] for p in verts_mm)

    # Total height H dimension on left (measured from heel base datum p1_mm[1] to crest_right[1] = H)
    y_h_bot = p1_mm[1]
    y_h_top = crest_right[1]
    dim_h = msp.add_linear_dim(
        base=(min_vx - 1650.0, 0.5 * (y_h_bot + y_h_top)),
        p1=(min_vx, y_h_bot),
        p2=(min_vx, y_h_top),
        angle=90.0,
        override=dim_override,
        dxfattribs={"layer": "DIM"},
    )
    dim_h.render()

    # Top width b_top dimension above crest
    dim_top = msp.add_linear_dim(
        base=(0.5 * (crest_left[0] + crest_right[0]), max_vy + 650.0),
        p1=crest_left,
        p2=crest_right,
        angle=0.0,
        override=dim_override,
        dxfattribs={"layer": "DIM"},
    )
    dim_top.render()

    # Base width B dimension below cushion (aligned if base is inclined, horizontal otherwise)
    if abs(p1_mm[1] - p0_mm[1]) > 1.0:
        dim_b = msp.add_aligned_dim(
            p1=p0_mm,
            p2=p1_mm,
            distance=-550.0,
            override=dim_override,
            dxfattribs={"layer": "DIM"},
        )
        dim_b.render()
    else:
        dim_b = msp.add_linear_dim(
            base=(0.5 * (p0_mm[0] + p1_mm[0]), min_vy - 600.0),
            p1=p0_mm,
            p2=p1_mm,
            angle=0.0,
            override=dim_override,
            dxfattribs={"layer": "DIM"},
        )
        dim_b.render()

    if wall_type == "cantilever":
        if h_slab_mm > 20.0:
            p_heel_top = (p1_mm[0] - h_slab_mm * nx_down, p1_mm[1] - h_slab_mm * ny_down)
            d_slab = msp.add_aligned_dim(
                p1=p1_mm,
                p2=p_heel_top,
                distance=-260.0,
                override=dim_override,
                dxfattribs={"layer": "DIM"},
            )
            d_slab.render()
        toe_sub = (p0_mm, (p0_mm[0] + b_toe_mm * tx_u, p0_mm[1] + b_toe_mm * ty_u))
        heel_sub = ((p1_mm[0] - b_heel_mm * tx_u, p1_mm[1] - b_heel_mm * ty_u), p1_mm)
        for p_a, p_b in (toe_sub, heel_sub):
            if math.hypot(p_b[0] - p_a[0], p_b[1] - p_a[1]) > 20.0:
                if abs(p1_mm[1] - p0_mm[1]) > 1.0:
                    d_sub = msp.add_aligned_dim(
                        p1=p_a,
                        p2=p_b,
                        distance=-280.0,
                        override=dim_override,
                        dxfattribs={"layer": "DIM"},
                    )
                else:
                    d_sub = msp.add_linear_dim(
                        base=(0.5 * (p_a[0] + p_b[0]), min_vy - 320.0),
                        p1=p_a,
                        p2=p_b,
                        angle=0.0,
                        override=dim_override,
                        dxfattribs={"layer": "DIM"},
                    )
                d_sub.render()

    # 7. Engineering callouts & scaled A3 Sheet Frame + Title Block
    if weep_elevs_mm:
        yw0 = weep_elevs_mm[0]
        msp.add_text(
            f"Φ{weep_dia_mm:g} PVC泄水孔 i={weep_slope * 100.0:g}%",
            dxfattribs={"layer": "TEXT", "style": "RW_ZH", "height": txt_h * 0.9},
        ).set_placement((min_vx - 1350.0, yw0 - txt_h * 1.4))
    if filter_poly:
        msp.add_text(
            f"{filter_thick_mm:g}厚级配碎石反滤层",
            dxfattribs={"layer": "TEXT", "style": "RW_ZH", "height": txt_h * 0.9},
        ).set_placement((filter_poly[1][0] + 180.0, 0.5 * (filter_poly[0][1] + filter_poly[2][1])))
    msp.add_text(
        f"墙后填土坡角 β={beta_deg:g}°",
        dxfattribs={"layer": "TEXT", "style": "RW_ZH", "height": txt_h * 0.9},
    ).set_placement((crest_right[0] + 450.0, crest_right[1] + 220.0))
    msp.add_text(
        f"{cushion_thick_mm:g}厚C15素混凝土垫层",
        dxfattribs={"layer": "TEXT", "style": "RW_ZH", "height": txt_h * 0.85},
    ).set_placement((p0_mm[0], min_vy - 980.0))

    # Scaled A3 frame (aspect 420:297) comfortably enclosing geometry + notes + bottom-right title block
    span_x = max(bf_end[0] - (min_vx - 2000.0), 6500.0)
    span_y = max(max(max_vy, bf_end[1]) - (min_vy - 1600.0), 5200.0)
    scale_s = max(math.ceil(span_x / 330.0), math.ceil(span_y / 215.0), 20)
    fw_mm = 420.0 * scale_s
    fh_mm = 297.0 * scale_s
    fx0 = min_vx - 2500.0
    fy0 = min_vy - 1850.0
    msp.add_lwpolyline(
        [(fx0, fy0), (fx0 + fw_mm, fy0), (fx0 + fw_mm, fy0 + fh_mm), (fx0, fy0 + fh_mm)],
        close=True,
        dxfattribs={"layer": "FRAME"},
    )
    in_m = 10.0 * scale_s
    in_l = 25.0 * scale_s
    ix0, iy0, ix1, iy1 = fx0 + in_l, fy0 + in_m, fx0 + fw_mm - in_m, fy0 + fh_mm - in_m
    msp.add_lwpolyline([(ix0, iy0), (ix1, iy0), (ix1, iy1), (ix0, iy1)], close=True, dxfattribs={"layer": "FRAME"})

    tb_w = 180.0 * scale_s
    tb_h = 36.0 * scale_s
    tb_x = ix1 - tb_w
    tb_y = iy0
    msp.add_lwpolyline(
        [(tb_x, tb_y), (ix1, tb_y), (ix1, tb_y + tb_h), (tb_x, tb_y + tb_h)],
        close=True,
        dxfattribs={"layer": "FRAME"},
    )
    msp.add_line((tb_x, tb_y + 0.5 * tb_h), (ix1, tb_y + 0.5 * tb_h), dxfattribs={"layer": "FRAME"})
    engineering_passed = bool(stability.get("status") == "passed" and stability.get("overall_passed", True))
    verdict_zh = "合格" if engineering_passed else "不合格"
    kc_val = float(stability["sliding_check"]["kc_factor"])
    kc_req = float(stability["sliding_check"]["required_kc"])
    k0_val = float(stability["overturning_check"]["k0_factor"])
    k0_req = float(stability["overturning_check"]["required_k0"])

    msp.add_text(
        f"验算结论: {verdict_zh}  (Kc={kc_val:.2f}, Kc_min={kc_req:g}; K0={k0_val:.2f}, K0_min={k0_req:g})",
        dxfattribs={"layer": "TEXT", "style": "RW_ZH", "height": 2.4 * scale_s},
    ).set_placement((tb_x + 2.0 * scale_s, tb_y + tb_h + 3.5 * scale_s))
    msp.add_text(
        f"图名: {title}",
        dxfattribs={"layer": "TEXT", "style": "RW_ZH", "height": 3.2 * scale_s},
    ).set_placement((tb_x + 5.0 * scale_s, tb_y + 0.62 * tb_h))
    msp.add_text(
        f"图号: {drawing_no}  规范: JTG D30-2015  Kc={kc_val:.2f}(Kc_min={kc_req:g})  K0={k0_val:.2f}(K0_min={k0_req:g})  验算结论: {verdict_zh}",
        dxfattribs={"layer": "TEXT", "style": "RW_ZH", "height": 2.1 * scale_s},
    ).set_placement((tb_x + 5.0 * scale_s, tb_y + 0.14 * tb_h))

    save_dxf(doc, out_path)
    reopened = ezdxf.readfile(out_path)
    auditor = reopened.audit()
    dim_cnt = sum(1 for e in reopened.modelspace() if e.dxftype() == "DIMENSION")
    dxf_ok = len(auditor.errors) == 0
    overall_ok = dxf_ok and engineering_passed

    return {
        "status": "passed" if overall_ok else "failed",
        "passed": overall_ok,
        "dxf_generated": dxf_ok,
        "dxf_audit_passed": dxf_ok,
        "engineering_passed": engineering_passed,
        "dxf_path": str(out_path),
        "wall_type": wall_type,
        "scale": f"1:{scale_s}",
        "weep_hole_count": len(weep_elevs_mm),
        "has_inverted_filter": bool(filter_poly),
        "dimension_count": dim_cnt,
        "entity_count": len(list(reopened.modelspace())),
        "audit_error_count": len(auditor.errors),
        "stability": stability,
    }
