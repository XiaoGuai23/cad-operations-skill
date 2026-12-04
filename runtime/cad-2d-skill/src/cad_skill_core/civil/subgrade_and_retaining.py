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
from typing import Any, Literal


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
) -> dict[str, Any]:
    """Compute active earth thrust per meter of retaining wall (kN/m) via Coulomb or Rankine theory.

    Angle convention (`wall_back_alpha_deg` measured from vertical):
    - `alpha = 0`: vertical wall back;
    - `alpha > 0`: inclined backward onto retained backfill (`仰斜式`, reduces `Ka` and increases downward `E_ay`);
    - `alpha < 0`: overhanging retained backfill (`俯斜式`, increases `Ka`).
    """
    h_m = _length_to_m(wall_height_m, length_unit)
    if h_m <= 0.0 or backfill_gamma_kn_m3 <= 0.0:
        raise ValueError("wall_height_m and backfill_gamma_kn_m3 must be > 0")
    if not (5.0 <= backfill_phi_deg <= 60.0):
        raise ValueError(f"backfill_phi_deg must be within [5, 60], got {backfill_phi_deg}")
    if abs(wall_back_alpha_deg) > 35.0:
        raise ValueError(f"wall_back_alpha_deg must be within [-35, 35], got {wall_back_alpha_deg}")
    if backfill_slope_beta_deg >= backfill_phi_deg:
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
        if delta_deg < 0.0 or delta_deg > backfill_phi_deg:
            raise ValueError(f"wall_friction_delta_deg must be in [0, phi], got {delta_deg}")
        phi_rad = math.radians(backfill_phi_deg)
        alpha_rad = math.radians(alpha_deg)
        delta_rad = math.radians(delta_deg)
        beta_rad = math.radians(backfill_slope_beta_deg)

        num = math.cos(phi_rad + alpha_rad) ** 2
        sin_prod = math.sin(phi_rad + delta_rad) * math.sin(phi_rad - beta_rad)
        cos_prod = math.cos(alpha_rad + delta_rad) * math.cos(alpha_rad - beta_rad)
        if cos_prod <= 1e-9 or sin_prod < 0.0:
            raise ValueError("invalid Coulomb wedge geometry for supplied angles")
        sqrt_term = math.sqrt(sin_prod / cos_prod)
        den = (math.cos(alpha_rad) ** 2) * math.cos(alpha_rad + delta_rad) * ((1.0 + sqrt_term) ** 2)
        ka = num / den
        inclination_rad = alpha_rad + delta_rad

    surcharge_info = compute_jtg_vehicle_surcharge_heq(
        h_m,
        backfill_gamma_kn_m3,
        explicit_surcharge_q=vehicle_surcharge_q,
        surcharge_unit=surcharge_unit,
    )
    h_eq_m = surcharge_info["h_eq_m"]

    ea_soil = 0.5 * backfill_gamma_kn_m3 * (h_m**2) * ka
    ea_surcharge = backfill_gamma_kn_m3 * h_eq_m * h_m * ka
    ea_total = ea_soil + ea_surcharge

    cos_inc = math.cos(inclination_rad)
    sin_inc = math.sin(inclination_rad)
    eax_soil = ea_soil * cos_inc
    eay_soil = ea_soil * sin_inc
    eax_surcharge = ea_surcharge * cos_inc
    eay_surcharge = ea_surcharge * sin_inc

    z_soil_m = h_m / 3.0
    z_surcharge_m = 0.5 * h_m
    z_resultant_m = (
        (ea_soil * z_soil_m + ea_surcharge * z_surcharge_m) / ea_total
        if ea_total > 1e-12
        else z_soil_m
    )

    return {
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


def check_retaining_wall_stability(
    *,
    wall_height_m: float = 5.0,
    top_width_m: float = 0.80,
    base_width_m: float = 2.60,
    toe_projection_m: float = 0.0,
    heel_projection_m: float = 0.0,
    base_slab_thick_m: float = 0.0,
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
) -> dict[str, Any]:
    """Verify highway gravity/cantilever retaining wall sliding, overturning, eccentricity & bearing stability.

    Enforces JTG D30-2015 Table 5.4.2-1 & §5.4.4-§5.4.6 partial-factor rules:
    - Favorable permanent self-weight / heel-soil weight MUST use `gamma_g_favorable <= 1.0` (never 1.2!);
    - Favorable live surcharge over heel slab uses `psi_q_favorable_heel == 0.0` during sliding/overturning resistance;
    - Unfavorable lateral soil earth thrust & vehicle surcharge thrust use `gamma_g_earth_unfavorable = 1.4` and `gamma_Q = 1.4`.
    """
    if gamma_g_favorable > 1.0 + 1e-9:
        raise ValueError(
            f"gamma_g_favorable ({gamma_g_favorable}) must not exceed 1.0 per JTG D30-2015 Table 5.4.2-1 "
            "(favorable permanent gravity cannot be amplified)"
        )
    if gamma_g_favorable <= 0.0 or gamma_g_earth_unfavorable < 1.0 or gamma_q_unfavorable < 1.0 or gamma_0 <= 0.0:
        raise ValueError("invalid partial factors for retaining wall stability verification")
    if psi_q_favorable_heel < 0.0 or psi_q_favorable_heel > 1.0:
        raise ValueError("psi_q_favorable_heel must be within [0, 1]")

    h_m = _length_to_m(wall_height_m, length_unit)
    b_top = _length_to_m(top_width_m, length_unit)
    b_base = _length_to_m(base_width_m, length_unit)
    b_toe = _length_to_m(toe_projection_m, length_unit)
    b_heel = _length_to_m(heel_projection_m, length_unit)
    h_slab = _length_to_m(base_slab_thick_m, length_unit)
    fa_kpa = _pressure_to_kpa(allowable_bearing_fa_kpa, bearing_unit)

    if h_m <= 0.0 or b_top <= 0.0 or b_base <= 0.0 or base_friction_mu <= 0.0 or fa_kpa <= 0.0:
        raise ValueError("wall dimensions, friction coefficient mu, and bearing capacity fa must be > 0")
    if b_toe < 0.0 or b_heel < 0.0 or h_slab < 0.0 or h_slab >= h_m:
        raise ValueError("invalid toe/heel/base_slab dimensions")

    # Decompose wall cross-section about front bottom toe (0, 0), +x toward backfill heel, +y upward
    if h_slab > 0.0 and (b_toe > 0.0 or b_heel > 0.0):
        # Cantilever retaining wall: base slab [0, b_base] x [0, h_slab] + stem of top width b_top, bottom width b_stem_bot
        b_stem_bot = b_base - b_toe - b_heel
        if b_stem_bot < b_top - 1e-6 or b_stem_bot <= 0.0:
            raise ValueError("base_width_m must accommodate toe_projection_m + stem + heel_projection_m")
        h_stem = h_m - h_slab
        a_slab = b_base * h_slab
        x_slab = 0.5 * b_base
        # Stem rectangle (right side adjacent to heel) + optional front batter triangle
        taper_front = b_stem_bot - b_top
        a_stem_rect = b_top * h_stem
        x_stem_rect = b_toe + taper_front + 0.5 * b_top
        a_stem_tri = 0.5 * taper_front * h_stem
        x_stem_tri = b_toe + (2.0 / 3.0) * taper_front
        g_wall = wall_unit_weight_kn_m3 * (a_slab + a_stem_rect + a_stem_tri)
        m_wall_toe = wall_unit_weight_kn_m3 * (
            a_slab * x_slab + a_stem_rect * x_stem_rect + a_stem_tri * x_stem_tri
        )
        # Backfill soil block resting directly over heel slab
        g_heel_soil = backfill_gamma_kn_m3 * (b_heel * h_stem)
        x_heel_soil = b_base - 0.5 * b_heel
        m_heel_soil_toe = g_heel_soil * x_heel_soil
        wall_type = "cantilever"
        ep_method: Literal["coulomb", "rankine"] = "rankine" if wall_friction_delta_deg is None else earth_pressure_method
    else:
        # Gravity trapezoidal retaining wall: base [0, b_base], top width b_top at y = h_m
        if b_base < b_top - 1e-6:
            raise ValueError("gravity wall base_width_m must be >= top_width_m")
        front_batter = b_base - b_top
        a_rect = b_top * h_m
        x_rect = front_batter + 0.5 * b_top
        a_tri = 0.5 * front_batter * h_m
        x_tri = (2.0 / 3.0) * front_batter
        g_wall = wall_unit_weight_kn_m3 * (a_rect + a_tri)
        m_wall_toe = wall_unit_weight_kn_m3 * (a_rect * x_rect + a_tri * x_tri)
        g_heel_soil = 0.0
        m_heel_soil_toe = 0.0
        wall_type = "gravity"
        ep_method = earth_pressure_method

    ep = compute_coulomb_active_earth_pressure(
        wall_height_m=h_m,
        length_unit="m",
        backfill_gamma_kn_m3=backfill_gamma_kn_m3,
        backfill_phi_deg=backfill_phi_deg,
        wall_back_alpha_deg=0.0 if wall_type == "cantilever" else wall_back_alpha_deg,
        wall_friction_delta_deg=0.0 if (wall_type == "cantilever" and ep_method == "rankine") else wall_friction_delta_deg,
        backfill_slope_beta_deg=backfill_slope_beta_deg,
        vehicle_surcharge_q=vehicle_surcharge_q,
        surcharge_unit=surcharge_unit,
        method=ep_method,
    )

    eax_g = float(ep["eax_soil_kn_m"])
    eay_g = float(ep["eay_soil_kn_m"])
    eax_q = float(ep["eax_surcharge_kn_m"])
    eay_q = float(ep["eay_surcharge_kn_m"])
    z_g = float(ep["lever_arm_soil_m"])
    z_q = float(ep["lever_arm_surcharge_m"])
    # Horizontal x-coordinate where active thrust crosses the virtual vertical/inclined back plane
    alpha_back_rad = 0.0 if wall_type == "cantilever" else math.radians(wall_back_alpha_deg)
    x_ea_g = max(0.0, b_base - z_g * math.tan(alpha_back_rad))
    x_ea_q = max(0.0, b_base - z_q * math.tan(alpha_back_rad))

    # Optional live surcharge vertical weight over cantilever heel (excluded when psi_q_favorable_heel == 0)
    q_heel_live = (float(ep["equivalent_surcharge_kpa"]) * b_heel) if wall_type == "cantilever" else 0.0
    m_heel_live_toe = q_heel_live * (b_base - 0.5 * b_heel)

    # 1. Characteristic Anti-Sliding Stability Kc (JTG D30-2015 §5.4.4, inclined base tilt tan_alpha0)
    alpha0_rad = math.atan(base_tilt_tan_alpha0)
    cos_a0 = math.cos(alpha0_rad)
    sin_a0 = math.sin(alpha0_rad)

    v_stab_char = g_wall + g_heel_soil + eay_g + psi_q_favorable_heel * (q_heel_live + eay_q)
    h_drive_char = eax_g + eax_q
    n_base_char = v_stab_char * cos_a0 + h_drive_char * sin_a0
    t_drive_char = max(1e-6, h_drive_char * cos_a0 - v_stab_char * sin_a0)
    kc = (base_friction_mu * n_base_char) / t_drive_char
    sliding_char_passed = kc >= min_sliding_kc - 1e-9

    # ULS Partial-Factor Sliding Check: favorable permanent * gamma_g_favorable (1.0), unfavorable thrust * 1.4
    v_stab_uls = gamma_g_favorable * (g_wall + g_heel_soil + max(0.0, eay_g)) + (
        gamma_g_earth_unfavorable * min(0.0, eay_g)
    ) + psi_q_favorable_heel * q_heel_live
    h_drive_uls = gamma_0 * (gamma_g_earth_unfavorable * eax_g + gamma_q_unfavorable * eax_q)
    n_base_uls = v_stab_uls * cos_a0 + h_drive_uls * sin_a0
    t_drive_uls = max(1e-6, h_drive_uls * cos_a0 - v_stab_uls * sin_a0)
    # Resistance partial factor gamma_Rc aligned with min_sliding_kc / 1.4 (~0.93 -> conservative >= 1.0)
    sliding_uls_resist = base_friction_mu * n_base_uls
    sliding_uls_passed = sliding_uls_resist >= t_drive_uls - 1e-9

    # 2. Anti-Overturning Stability K0 about front toe (0, 0) (JTG D30-2015 §5.4.5)
    m_stab_char = (
        m_wall_toe
        + m_heel_soil_toe
        + max(0.0, eay_g) * x_ea_g
        + psi_q_favorable_heel * (m_heel_live_toe + max(0.0, eay_q) * x_ea_q)
    )
    m_overturn_char = (
        eax_g * z_g
        + eax_q * z_q
        + abs(min(0.0, eay_g)) * x_ea_g
        + abs(min(0.0, eay_q)) * x_ea_q
    )
    k0 = m_stab_char / max(m_overturn_char, 1e-6)
    overturning_char_passed = k0 >= min_overturning_k0 - 1e-9

    m_stab_uls = gamma_g_favorable * (m_wall_toe + m_heel_soil_toe + max(0.0, eay_g) * x_ea_g)
    m_overturn_uls = gamma_0 * (
        gamma_g_earth_unfavorable * (eax_g * z_g + abs(min(0.0, eay_g)) * x_ea_g)
        + gamma_q_unfavorable * (eax_q * z_q + abs(min(0.0, eay_q)) * x_ea_q)
    )
    overturning_uls_passed = m_stab_uls >= m_overturn_uls - 1e-9

    # 3. Base Resultant Eccentricity & Foundation Bearing Stress (JTG D30-2015 §5.4.6 / JTG 3363-2019 §4.2)
    n_serv = g_wall + g_heel_soil + eay_g + eay_q
    m_net_toe = (m_wall_toe + m_heel_soil_toe + eay_g * x_ea_g + eay_q * x_ea_q) - (eax_g * z_g + eax_q * z_q)
    x_res = m_net_toe / max(n_serv, 1e-6)
    ecc_m = 0.5 * b_base - x_res
    e_limit_m = (b_base / 6.0) if foundation_type == "soil" else (b_base / 4.0)
    ecc_passed = abs(ecc_m) <= e_limit_m + 1e-9 and x_res > 0.0

    if abs(ecc_m) <= b_base / 6.0 + 1e-9:
        p_max_kpa = (n_serv / b_base) * (1.0 + 6.0 * abs(ecc_m) / b_base)
        p_min_kpa = (n_serv / b_base) * (1.0 - 6.0 * abs(ecc_m) / b_base)
    elif x_res > 1e-6:
        p_max_kpa = (2.0 * n_serv) / (3.0 * x_res)
        p_min_kpa = 0.0
    else:
        p_max_kpa = float("inf")
        p_min_kpa = -float("inf")

    bearing_passed = ecc_passed and (p_max_kpa <= 1.20 * fa_kpa + 1e-6) and (0.5 * (p_max_kpa + max(0.0, p_min_kpa)) <= fa_kpa + 1e-6)
    sliding_passed = sliding_char_passed and sliding_uls_passed
    overturning_passed = overturning_char_passed and overturning_uls_passed
    all_passed = sliding_passed and overturning_passed and bearing_passed

    return {
        "code": "JTG D30-2015",
        "wall_type": wall_type,
        "status": "passed" if all_passed else "failed",
        "partial_factors": {
            "gamma_0": gamma_0,
            "gamma_g_favorable": gamma_g_favorable,
            "gamma_g_earth_unfavorable": gamma_g_earth_unfavorable,
            "gamma_q_unfavorable": gamma_q_unfavorable,
            "psi_q_favorable_heel": psi_q_favorable_heel,
        },
        "loads_kn_per_m": {
            "wall_self_weight_kn_m": round(g_wall, 3),
            "heel_soil_weight_kn_m": round(g_heel_soil, 3),
            "eax_soil_kn_m": round(eax_g, 3),
            "eay_soil_kn_m": round(eay_g, 3),
            "eax_surcharge_kn_m": round(eax_q, 3),
            "eay_surcharge_kn_m": round(eay_q, 3),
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
    if compaction_shrinkage_factor <= 0.0:
        raise ValueError("compaction_shrinkage_factor must be > 0")
    a_u = str(area_unit).strip().lower()
    area_scale = 1.0 if a_u == "m2" else (1e-4 if a_u == "cm2" else (1e-6 if a_u == "mm2" else -1.0))
    if area_scale < 0.0:
        raise ValueError(f"unsupported area_unit {area_unit!r}; expected 'm2', 'cm2', or 'mm2'")
    m_norm = str(method).strip().lower()
    if m_norm not in {"prismoidal", "average_end_area"}:
        raise ValueError(f"method must be 'prismoidal' or 'average_end_area', got {method!r}")

    parsed = sorted(
        [
            {
                "station_m": _length_to_m(float(s["station"]), str(s.get("station_unit", length_unit))),
                "fill_m2": max(0.0, float(s.get("fill_area", 0.0)) * area_scale),
                "cut_m2": max(0.0, float(s.get("cut_area", 0.0)) * area_scale),
            }
            for s in sections
        ],
        key=lambda x: x["station_m"],
    )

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
