"""IEC 60909 / DL/T 5222 Short-Circuit Calculation, Breaker Stability Check & Secondary Control Schematic DXF.

Extends electrical primary SLD drafting with:
1. Three-phase symmetrical short-circuit current (Ik''), peak impulse current (ip), short-circuit MVA (Sk''),
   IEC 60909-0 §4.6 / DL/T 5222 thermal equivalent current & Joule integral (`I_th^2 * t_k = I_k''^2 * (m + n) * t_k`),
   strict physical transformer loss validation (`ur_pct < uk_pct`), and switchgear dynamic/thermal verification;
2. Standard DC110V/220V circuit-breaker trip/close anti-pumping secondary control schematic + adaptive multi-row /
   multi-column terminal block DXF (`generate_secondary_control_dxf`) with zero title-block collision.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
from pathlib import Path
from typing import Any, Literal

import ezdxf


DEFAULT_SECONDARY_TERMINAL_ROWS: tuple[tuple[str, str, str, str], ...] = (
    ("1XD:1", "+KM", "控制电源正极小母线", "101"),
    ("1XD:2", "-KM", "控制电源负极小母线", "102"),
    ("1XD:3", "HQ+", "手动/遥合闸脉冲输入", "103"),
    ("1XD:4", "HQ-in", "至断路器机构合闸线圈", "107"),
    ("1XD:5", "TQ+", "保护/手跳脉冲输入", "133"),
    ("1XD:6", "TQ-in", "至断路器机构跳闸线圈", "137"),
    ("1XD:7", "TWJ", "跳闸位置继电器遥信", "201"),
    ("1XD:8", "HWJ", "合闸位置继电器遥信", "203"),
    ("1XD:9", "QF-a", "断路器常开辅助触点", "301"),
    ("1XD:10", "QF-b", "断路器常闭辅助触点", "303"),
    ("1XD:11", "SF6-Alm", "机构低气压闭锁告警", "401"),
    ("1XD:12", "Spr-Unch", "弹簧未储能闭锁信号", "403"),
)


def _phi_exp(z: float) -> float:
    """Evaluate `(1 - exp(-z)) / z` accurately across `(0, +inf)` without cancellation."""
    if abs(z) < 1e-8:
        return 1.0 - 0.5 * z + (z * z) / 6.0
    return -math.expm1(-z) / z


def compute_iec60909_thermal_factors(
    kappa: float,
    fault_clearing_time_s: float,
    *,
    frequency_hz: float = 50.0,
    ik_initial_to_steady_ratio: float = 1.0,
    ac_decay_factor_n: float | None = None,
) -> tuple[float, float]:
    """Compute IEC 60909-0 §4.6 / DL/T 5222 thermal heat-effect factors `(m, n)`.

    - `m`: d.c. (aperiodic) component heat factor per IEC 60909-0 Eq. (103) / Annex A:
      `m = (1 / (2 * f * t_k * ln(kappa - 1))) * (exp(4 * f * t_k * ln(kappa - 1)) - 1)`
    - `n`: a.c. (periodic) component heat factor (`n = 1.0` for far-from-generator faults
      where `I_k'' / I_k == 1`; decaying subtransient/transient integral for `I_k'' / I_k > 1`).
    """
    if not math.isfinite(fault_clearing_time_s) or fault_clearing_time_s <= 0.0:
        raise ValueError(f"fault_clearing_time_s must be finite and positive, got {fault_clearing_time_s}")
    if not math.isfinite(frequency_hz) or frequency_hz <= 0.0:
        raise ValueError(f"frequency_hz must be finite and positive, got {frequency_hz}")
    if not math.isfinite(kappa) or kappa < 1.0 or kappa > 2.0:
        raise ValueError(f"kappa must be finite and within [1.0, 2.0], got {kappa}")

    # IEC 60909-0 §4.3.1.1 Eq. (55): kappa = 1.02 + 0.98 * exp(-3 * R / X).
    # Purely resistive circuits (X/R -> 0) sit at the kappa = 1.02 floor where the physical
    # DC time constant T_dc = X / (2 * pi * f * R) -> 0, so the DC heat factor m -> 0.
    if kappa <= 1.02 + 1e-6:
        m_val = 0.0
    elif kappa >= 2.0 - 1e-9:
        m_val = 2.0
    elif kappa < 1.06:
        s = (kappa - 1.02) / 0.04
        w = s * s * (3.0 - 2.0 * s)
        log_phys = (2.0 * math.pi / 3.0) * math.log((kappa - 1.02) / 0.98)
        log_iec = math.log(kappa - 1.0)
        log_eff = (1.0 - w) * log_phys + w * log_iec
        u = 2.0 * frequency_hz * fault_clearing_time_s * log_eff
        m_raw = 2.0 * (1.0 + u) if abs(u) < 1e-8 else (math.expm1(2.0 * u) / u)
        m_val = max(0.0, w * m_raw)
    else:
        u = 2.0 * frequency_hz * fault_clearing_time_s * math.log(kappa - 1.0)
        if abs(u) < 1e-8:
            m_val = 2.0 * (1.0 + u)
        else:
            m_val = math.expm1(2.0 * u) / u

    if ac_decay_factor_n is not None:
        n_explicit = float(ac_decay_factor_n)
        if not math.isfinite(n_explicit) or n_explicit <= 0.0 or n_explicit > 1.0 + 1e-6:
            raise ValueError(f"ac_decay_factor_n must be in (0, 1], got {ac_decay_factor_n}")
        n_val = min(1.0, n_explicit)
    else:
        ratio = float(ik_initial_to_steady_ratio)
        if not math.isfinite(ratio) or ratio < 1.0 - 1e-6:
            raise ValueError(f"ik_initial_to_steady_ratio must be >= 1.0, got {ik_initial_to_steady_ratio}")
        if ratio <= 1.0 + 1e-6:
            n_val = 1.0
        else:
            q = 1.0 / ratio
            a1 = 0.35 * (1.0 - q)
            a2 = 0.65 * (1.0 - q)
            tau1, tau2 = 0.05, 0.65
            tk = fault_clearing_time_s
            n_val = (
                q * q
                + 2.0 * q * a1 * _phi_exp(tk / tau1)
                + 2.0 * q * a2 * _phi_exp(tk / tau2)
                + (a1 * a1) * _phi_exp(2.0 * tk / tau1)
                + (a2 * a2) * _phi_exp(2.0 * tk / tau2)
                + 2.0 * a1 * a2 * _phi_exp(tk * (1.0 / tau1 + 1.0 / tau2))
            )

    return m_val, n_val


def _estimate_default_load_loss_kw(sn_mva: float, uk_pct: float) -> float:
    """Estimate default oil-immersed transformer load loss `P_k` (kW) per GB/T 6451 empirical power law.

    Anchored at `195.0 kW` for `50.0 MVA` (`P_k = 195.0 * (S_n / 50.0)^0.78`), matching S11/S13/SZ11
    loss tables across `0.1 MVA .. 240+ MVA` (e.g. `1 MVA -> 9.2 kW`, `2 MVA -> 15.8 kW`, `4 MVA -> 27.2 kW`)
    while guarding `ur_pct <= 0.35 * uk_pct` when no explicit loss is specified.
    """
    pk_est = 195.0 * ((sn_mva / 50.0) ** 0.78)
    max_safe_pk = 0.35 * uk_pct * 10.0 * sn_mva
    return min(pk_est, max_safe_pk)


def compute_short_circuit_and_breaker_check(
    spec: Mapping[str, Any],
    *,
    fault_mode: Literal["max", "min"] | None = None,
) -> dict[str, Any]:
    """Compute IEC 60909 / DL/T 5222 3-phase short-circuit currents and verify switchgear stability.

    Supported `spec` keys:
      - `fault_mode`: `"max"` | `"min"` (default `"max"`; `"min"` selects IEC 60909-0 Table 1 `c_min` while keeping `Z_Q` & `K_T` on `c_max`)
      - `hv_voltage_kv`: float (default 110.0)
      - `lv_voltage_kv`: float (default 10.5)
      - `transformer_hv_kv` / `transformer_lv_kv`: float (optional rated winding voltages for Eq. 18 `t_r = U_rTHV / U_rTLV`)
      - `system_short_circuit_mva`: float (default 3500.0)
      - `system_x_over_r`: float (default 12.0)
      - `transformer_mva`: float (default 50.0)
      - `transformer_uk_pct` / `uk_pct`: float (default 10.5)
      - `transformer_load_loss_kw` / `load_loss_kw`: float (default MVA-scaled per GB/T 6451)
      - `parallel_transformers`: int (default 1)
      - `fault_clearing_time_s`: float (default 0.5)
      - `nominal_frequency_hz`: float (default 50.0)
      - `ik_initial_to_steady_ratio`: float (default 1.0, far-from-generator)
      - `ac_decay_factor_n`: float | None (optional explicit IEC 60909 `n`)
      - `voltage_factor_c`: float | None (optional global override for both HV and LV sides)
      - `voltage_factor_c_hv`: float (default `c_max` or `c_min` per IEC 60909-0 Table 1)
      - `voltage_factor_c_lv`: float (default `c_max` or `c_min` per IEC 60909-0 Table 1)
      - `hv_breaker`: {"model": str, "rated_breaking_ka": float, "rated_peak_ka": float, "rated_thermal_ka": float, "thermal_time_s": float}
      - `lv_breaker`: {"model": str, "rated_breaking_ka": float, "rated_peak_ka": float, "rated_thermal_ka": float, "thermal_time_s": float}
    """
    if not isinstance(spec, Mapping):
        raise ValueError(f"spec must be a mapping, got {type(spec).__name__}")

    spec_mode_raw = spec.get("fault_mode")
    if fault_mode is not None and spec_mode_raw is not None:
        if str(fault_mode).strip().lower() != str(spec_mode_raw).strip().lower():
            raise ValueError(f"conflicting fault_mode={fault_mode!r} and spec['fault_mode']={spec_mode_raw!r}")
    raw_mode = fault_mode if fault_mode is not None else (spec_mode_raw if spec_mode_raw is not None else "max")
    eff_mode = str(raw_mode).strip().lower()
    if eff_mode not in {"max", "min"}:
        raise ValueError(f"fault_mode must be 'max' or 'min', got {raw_mode!r}")

    u_hv = float(spec.get("hv_voltage_kv", 110.0))
    u_lv = float(spec.get("lv_voltage_kv", 10.5))
    u_tr_hv = float(spec.get("transformer_hv_kv", u_hv))
    u_tr_lv = float(spec.get("transformer_lv_kv", u_lv))
    s_sys = float(spec.get("system_short_circuit_mva", 3500.0))
    xr_sys = float(spec.get("system_x_over_r", 12.0))
    s_tr = float(spec.get("transformer_mva", 50.0))
    uk_pct = float(spec.get("transformer_uk_pct", spec.get("uk_pct", 10.5)))
    explicit_ur_raw = spec.get("transformer_ur_pct", spec.get("ur_pct"))
    explicit_pk_raw = spec.get("transformer_load_loss_kw", spec.get("load_loss_kw"))
    n_par_raw = int(spec.get("parallel_transformers", 1))
    t_clear = float(spec.get("fault_clearing_time_s", 0.5))
    freq_hz = float(spec.get("nominal_frequency_hz", spec.get("frequency_hz", 50.0)))

    # IEC 60909-0:2016 Table 1:
    #   > 1 kV:   c_max = 1.10, c_min = 1.00
    #   <= 1 kV:  c_max = 1.05 (or 1.10), c_min = 0.95
    default_c_max_hv = 1.10 if u_hv > 1.0 else 1.05
    default_c_max_lv = 1.10 if u_lv > 1.0 else 1.05
    default_c_min_hv = 1.00 if u_hv > 1.0 else 0.95
    default_c_min_lv = 1.00 if u_lv > 1.0 else 0.95
    default_op_hv = default_c_min_hv if eff_mode == "min" else default_c_max_hv
    default_op_lv = default_c_min_lv if eff_mode == "min" else default_c_max_lv

    global_c = spec.get("voltage_factor_c")
    explicit_c_hv = spec.get("voltage_factor_c_hv")
    explicit_c_lv = spec.get("voltage_factor_c_lv")
    eff_exp_hv = explicit_c_hv if explicit_c_hv is not None else global_c
    eff_exp_lv = explicit_c_lv if explicit_c_lv is not None else global_c
    c_hv = float(eff_exp_hv if eff_exp_hv is not None else default_op_hv)
    c_lv = float(eff_exp_lv if eff_exp_lv is not None else default_op_lv)

    # Per IEC 60909-0 §4.2.1 Eq.(17) & §4.3.2.1 Eq.(12b), Z_Q and K_T ALWAYS use c_max
    # (never c_min — on >1kV systems c_min == 1.00 must NOT overwrite c_max == 1.10!).
    if spec.get("c_max_hv") is not None:
        c_max_hv = float(spec["c_max_hv"])
    elif (
        eff_mode == "max"
        and eff_exp_hv is not None
        and math.isfinite(c_hv)
        and (c_hv > default_c_min_hv + 1e-6 or (u_hv <= 1.0 and c_hv >= 1.0 - 1e-6))
    ):
        c_max_hv = c_hv
    else:
        c_max_hv = default_c_max_hv

    if spec.get("c_max_lv") is not None:
        c_max_lv = float(spec["c_max_lv"])
    elif (
        eff_mode == "max"
        and eff_exp_lv is not None
        and math.isfinite(c_lv)
        and (c_lv > default_c_min_lv + 1e-6 or (u_lv <= 1.0 and c_lv >= 1.0 - 1e-6))
    ):
        c_max_lv = c_lv
    else:
        c_max_lv = default_c_max_lv

    ik_ratio = float(spec.get("ik_initial_to_steady_ratio", 1.0))
    explicit_n = spec.get("ac_decay_factor_n")

    for fname, fval in (
        ("hv_voltage_kv", u_hv),
        ("lv_voltage_kv", u_lv),
        ("transformer_hv_kv", u_tr_hv),
        ("transformer_lv_kv", u_tr_lv),
        ("system_short_circuit_mva", s_sys),
        ("system_x_over_r", xr_sys),
        ("transformer_mva", s_tr),
        ("transformer_uk_pct", uk_pct),
        ("fault_clearing_time_s", t_clear),
        ("nominal_frequency_hz", freq_hz),
        ("voltage_factor_c_hv", c_hv),
        ("voltage_factor_c_lv", c_lv),
        ("c_max_hv", c_max_hv),
        ("c_max_lv", c_max_lv),
    ):
        if not math.isfinite(fval) or fval <= 0.0:
            raise ValueError(f"{fname} must be finite and positive, got {fval}")

    if explicit_ur_raw is not None:
        ur_pct = float(explicit_ur_raw)
        if not math.isfinite(ur_pct) or ur_pct < 0.0:
            raise ValueError(f"ur_pct must be finite and non-negative, got {ur_pct}")
        pk_kw = ur_pct * 10.0 * s_tr
    elif explicit_pk_raw is not None:
        pk_kw = float(explicit_pk_raw)
        if not math.isfinite(pk_kw) or pk_kw < 0.0:
            raise ValueError(f"transformer_load_loss_kw must be finite and non-negative, got {pk_kw}")
        ur_pct = pk_kw / (10.0 * s_tr)
    else:
        pk_kw = _estimate_default_load_loss_kw(s_tr, uk_pct)
        ur_pct = pk_kw / (10.0 * s_tr)

    if n_par_raw < 1:
        raise ValueError(f"parallel_transformers must be >= 1, got {n_par_raw}")
    n_par = n_par_raw
    if ur_pct >= uk_pct:
        raise ValueError(
            f"Invalid transformer short-circuit parameters: resistive voltage drop ur_pct ({ur_pct:.4f}%) "
            f"must be strictly less than impedance voltage uk_pct ({uk_pct:.4f}%)"
        )
    ux_pct = math.sqrt(uk_pct * uk_pct - ur_pct * ur_pct)

    # 1. HV bus fault (K1): network impedance Z_Q uses nominal c_max_hv per IEC 60909-0 §4.2.1 Eq. (17);
    #    only the fault-point equivalent voltage source numerator uses the operating factor c_hv.
    z_sys_hv = (c_max_hv * u_hv * u_hv) / s_sys
    r_sys_hv = z_sys_hv / math.sqrt(1.0 + xr_sys * xr_sys)
    x_sys_hv = r_sys_hv * xr_sys
    ik_hv_ka = (c_hv * u_hv) / (math.sqrt(3.0) * z_sys_hv)
    kappa_hv = 1.02 + 0.98 * math.exp(-3.0 * (r_sys_hv / max(x_sys_hv, 1e-12)))
    ip_hv_ka = kappa_hv * math.sqrt(2.0) * ik_hv_ka
    sk_hv_mva = math.sqrt(3.0) * u_hv * ik_hv_ka
    m_hv, n_hv = compute_iec60909_thermal_factors(
        kappa_hv,
        t_clear,
        frequency_hz=freq_hz,
        ik_initial_to_steady_ratio=ik_ratio,
        ac_decay_factor_n=explicit_n,
    )
    ith_hv_ka = ik_hv_ka * math.sqrt(m_hv + n_hv)
    i2t_hv = (ik_hv_ka**2) * (m_hv + n_hv) * t_clear

    # 2. LV bus fault (K2) referred to u_lv per IEC 60909-0 Eq. (17)/(18) & Eq. (12b):
    #    - Upstream network feeder impedance is referred across transformer rated ratio `t_r = U_rTHV / U_rTLV`:
    #      `Z_Qt = Z_Q / t_r^2` (using upstream `c_max_hv`);
    #    - Transformer impedance correction factor `K_T` uses `c_max_lv` (`0.95 * c_max_lv / (1 + 0.6 * x_T)`).
    tr_ratio = u_tr_hv / u_tr_lv
    z_sys_lv = z_sys_hv / (tr_ratio * tr_ratio)
    r_sys_lv = z_sys_lv / math.sqrt(1.0 + xr_sys * xr_sys)
    x_sys_lv = r_sys_lv * xr_sys

    kt = 0.95 * c_max_lv / (1.0 + 0.6 * (ux_pct / 100.0))
    r_tr_lv = kt * (ur_pct / 100.0) * (u_lv * u_lv / s_tr) / n_par
    x_tr_lv = kt * (ux_pct / 100.0) * (u_lv * u_lv / s_tr) / n_par

    r_tot_lv = r_sys_lv + r_tr_lv
    x_tot_lv = x_sys_lv + x_tr_lv
    z_tot_lv = math.hypot(r_tot_lv, x_tot_lv)
    ik_lv_ka = (c_lv * u_lv) / (math.sqrt(3.0) * z_tot_lv)
    kappa_lv = 1.02 + 0.98 * math.exp(-3.0 * (r_tot_lv / max(x_tot_lv, 1e-12)))
    ip_lv_ka = kappa_lv * math.sqrt(2.0) * ik_lv_ka
    sk_lv_mva = math.sqrt(3.0) * u_lv * ik_lv_ka
    m_lv, n_lv = compute_iec60909_thermal_factors(
        kappa_lv,
        t_clear,
        frequency_hz=freq_hz,
        ik_initial_to_steady_ratio=ik_ratio,
        ac_decay_factor_n=explicit_n,
    )
    ith_lv_ka = ik_lv_ka * math.sqrt(m_lv + n_lv)
    i2t_lv = (ik_lv_ka**2) * (m_lv + n_lv) * t_clear

    def _verify_breaker(
        bus_label: str,
        ik_ka: float,
        ip_ka: float,
        ith_ka: float,
        m_fac: float,
        n_fac: float,
        i2t: float,
        cfg: Mapping[str, Any] | None,
        default_brk_ka: float,
    ) -> dict[str, Any]:
        c = dict(cfg or {})
        model = str(c.get("model", f"ZN/LW-{int(default_brk_ka)}kA"))
        i_brk = float(c.get("rated_breaking_ka", default_brk_ka))
        i_peak = float(c.get("rated_peak_ka", 2.5 * i_brk))
        i_th = float(c.get("rated_thermal_ka", i_brk))
        raw_t_th = c.get("thermal_time_s")
        if raw_t_th is None:
            raw_t_th = c.get("rated_thermal_time_s")
        if raw_t_th is None:
            raw_t_th = 4.0
        t_th = float(raw_t_th)
        if not math.isfinite(i_brk) or i_brk <= 0 or not math.isfinite(i_peak) or i_peak <= 0 or not math.isfinite(i_th) or i_th <= 0:
            raise ValueError(f"{bus_label} breaker current ratings must be finite and positive")
        if not math.isfinite(t_th) or t_th <= 0:
            raise ValueError(f"{bus_label} breaker thermal_time_s must be positive, got {t_th}")
        cap_i2t = (i_th**2) * t_th
        ok_brk = ik_ka <= i_brk + 1e-6
        ok_dyn = ip_ka <= i_peak + 1e-6
        ok_therm = i2t <= cap_i2t + 1e-6
        return {
            "bus": bus_label,
            "model": model,
            "breaking_ok": ok_brk,
            "dynamic_peak_ok": ok_dyn,
            "thermal_stability_ok": ok_therm,
            "passed": bool(ok_brk and ok_dyn and ok_therm),
            "demand_ik_ka": round(ik_ka, 3),
            "rated_breaking_ka": round(i_brk, 3),
            "demand_ip_ka": round(ip_ka, 3),
            "rated_peak_ka": round(i_peak, 3),
            "demand_ith_ka": round(ith_ka, 3),
            "thermal_m": round(m_fac, 4),
            "thermal_n": round(n_fac, 4),
            "rated_thermal_ka": round(i_th, 3),
            "thermal_time_s": round(t_th, 3),
            "rated_thermal_time_s": round(t_th, 3),
            "adopted_thermal_time_s": round(t_th, 3),
            "demand_i2t_ka2s": round(i2t, 2),
            "capacity_i2t_ka2s": round(cap_i2t, 2),
        }

    hv_check = _verify_breaker("HV", ik_hv_ka, ip_hv_ka, ith_hv_ka, m_hv, n_hv, i2t_hv, spec.get("hv_breaker"), 40.0)
    lv_check = _verify_breaker("LV", ik_lv_ka, ip_lv_ka, ith_lv_ka, m_lv, n_lv, i2t_lv, spec.get("lv_breaker"), 31.5)
    overall_passed = hv_check["passed"] and lv_check["passed"]

    return {
        "standard": "IEC 60909 / DL/T 5222",
        "status": "passed" if overall_passed else "failed",
        "fault_mode": eff_mode,
        "transformer_load_loss_kw": round(pk_kw, 3),
        "fault_clearing_time_s": round(t_clear, 4),
        "nominal_frequency_hz": round(freq_hz, 2),
        "voltage_factor_c_hv": round(c_hv, 4),
        "voltage_factor_c_lv": round(c_lv, 4),
        "c_max_hv": round(c_max_hv, 4),
        "c_max_lv": round(c_max_lv, 4),
        "hv_fault_k1": {
            "voltage_kv": u_hv,
            "voltage_factor_c": round(c_hv, 4),
            "c_max": round(c_max_hv, 4),
            "impedance_ohm": round(z_sys_hv, 5),
            "x_over_r": round(x_sys_hv / max(r_sys_hv, 1e-12), 4),
            "ik_initial_ka": round(ik_hv_ka, 3),
            "kappa": round(kappa_hv, 4),
            "ip_peak_ka": round(ip_hv_ka, 3),
            "sk_mva": round(sk_hv_mva, 2),
            "thermal_m": round(m_hv, 4),
            "thermal_n": round(n_hv, 4),
            "ith_thermal_ka": round(ith_hv_ka, 3),
            "thermal_i2t_ka2s": round(i2t_hv, 2),
        },
        "lv_fault_k2": {
            "voltage_kv": u_lv,
            "voltage_factor_c": round(c_lv, 4),
            "c_max": round(c_max_lv, 4),
            "kt_factor": round(kt, 5),
            "parallel_transformers": n_par,
            "ur_pct": round(ur_pct, 4),
            "ux_pct": round(ux_pct, 4),
            "x_over_r": round(x_tot_lv / max(r_tot_lv, 1e-12), 4),
            "system_impedance_lv_ohm": round(z_sys_lv, 6),
            "transformer_impedance_lv_ohm": round(math.hypot(r_tr_lv, x_tr_lv), 6),
            "impedance_ohm": round(z_tot_lv, 5),
            "ik_initial_ka": round(ik_lv_ka, 3),
            "kappa": round(kappa_lv, 4),
            "ip_peak_ka": round(ip_lv_ka, 3),
            "sk_mva": round(sk_lv_mva, 2),
            "thermal_m": round(m_lv, 4),
            "thermal_n": round(n_lv, 4),
            "ith_thermal_ka": round(ith_lv_ka, 3),
            "thermal_i2t_ka2s": round(i2t_lv, 2),
        },
        "breaker_checks": {"hv": hv_check, "lv": lv_check},
    }


def _normalize_terminal_rows(
    raw_rows: Sequence[Sequence[Any] | Mapping[str, Any]] | None,
) -> list[tuple[str, str, str, str]]:
    if raw_rows is None:
        return list(DEFAULT_SECONDARY_TERMINAL_ROWS)
    if isinstance(raw_rows, (str, bytes)) or not isinstance(raw_rows, Sequence):
        raise ValueError("terminal_rows must be a sequence of 4-tuples or mappings")
    if len(raw_rows) == 0:
        raise ValueError("terminal_rows must not be empty when provided")

    normalized: list[tuple[str, str, str, str]] = []
    for idx, item in enumerate(raw_rows):
        if isinstance(item, Mapping):
            tno = str(item.get("terminal_no") or item.get("terminal") or item.get("id") or f"1XD:{idx + 1}")
            cname = str(item.get("circuit") or item.get("name") or "")
            desc = str(item.get("description") or item.get("desc") or "")
            wno = str(item.get("wire_no") or item.get("wire") or "")
            normalized.append((tno, cname, desc, wno))
        elif isinstance(item, Sequence) and not isinstance(item, (str, bytes)):
            vals = [str(v) for v in item]
            if len(vals) != 4:
                raise ValueError(f"terminal_rows[{idx}] must have 4 elements (terminal_no, circuit, desc, wire_no), got {len(vals)}")
            normalized.append((vals[0], vals[1], vals[2], vals[3]))
        else:
            raise ValueError(f"invalid terminal_rows[{idx}] entry: {item!r}")
    return normalized


def generate_secondary_control_dxf(
    output_dxf: Path | str,
    *,
    bay_name: str = "110kV 出线1回断路器",
    dc_voltage_v: int = 220,
    drawing_no: str = "ELEC-SEC-01",
    terminal_rows: Sequence[Sequence[Any] | Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Generate an audited A3 DXF of a circuit-breaker trip/close anti-pumping control loop + terminal strip."""
    if int(dc_voltage_v) <= 0:
        raise ValueError(f"dc_voltage_v must be positive, got {dc_voltage_v}")
    dc_v = int(dc_voltage_v)
    rows = _normalize_terminal_rows(terminal_rows)

    out_path = Path(output_dxf).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    doc = ezdxf.new("R2018")
    doc.units = 4  # mm
    for lname, col, lw in (
        ("FRAME", 7, 50),
        ("DC_BUS", 1, 35),
        ("WIRE", 7, 18),
        ("EQUIP", 3, 25),
        ("TERMINAL", 4, 20),
        ("TEXT", 7, 18),
    ):
        if lname not in doc.layers:
            doc.layers.add(lname, color=col, lineweight=lw)

    if "SEC_ZH" not in doc.styles:
        doc.styles.add("SEC_ZH", font="SimSun.ttf")

    msp = doc.modelspace()
    W, H = 420.0, 297.0
    msp.add_lwpolyline([(0, 0), (W, 0), (W, H), (0, H), (0, 0)], dxfattribs={"layer": "FRAME"})
    msp.add_lwpolyline([(25, 10), (W - 10, 10), (W - 10, H - 10), (25, H - 10), (25, 10)], dxfattribs={"layer": "FRAME"})

    # Left schematic zone: DC +KM (y=245) & -KM (y=65)
    y_pos, y_neg = 245.0, 65.0
    x_left, x_right = 36.0, 256.0
    msp.add_line((x_left, y_pos), (x_right, y_pos), dxfattribs={"layer": "DC_BUS"})
    msp.add_line((x_left, y_neg), (x_right, y_neg), dxfattribs={"layer": "DC_BUS"})
    msp.add_text(f"+KM (DC{dc_v}V)", dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 3.5}).set_placement((x_left, y_pos + 3.0))
    msp.add_text(f"-KM (DC{dc_v}V)", dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 3.5}).set_placement((x_left, y_neg - 6.0))
    msp.add_text(f"{bay_name} 控制及防跳二次原理图", dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 5.0}).set_placement((68.0, 268.0))

    def _draw_jdot(jx: float, jy: float) -> None:
        msp.add_circle((jx, jy), 0.85, dxfattribs={"layer": "EQUIP"})

    def _draw_no_contact(cx: float, y_top: float, y_bot: float, label: str) -> None:
        msp.add_line((cx - 1.2, y_top), (cx + 1.2, y_top), dxfattribs={"layer": "EQUIP"})
        msp.add_line((cx - 1.2, y_bot), (cx + 1.2, y_bot), dxfattribs={"layer": "EQUIP"})
        msp.add_line((cx, y_bot), (cx + 4.2, y_top), dxfattribs={"layer": "EQUIP"})
        msp.add_text(label, dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 2.3}).set_placement(
            (cx + 5.2, 0.5 * (y_top + y_bot) - 1.0)
        )

    def _draw_nc_contact(cx: float, y_top: float, y_bot: float, label: str) -> None:
        msp.add_line((cx - 3.0, y_top), (cx + 3.0, y_top), dxfattribs={"layer": "EQUIP"})
        msp.add_line((cx - 1.2, y_bot), (cx + 1.2, y_bot), dxfattribs={"layer": "EQUIP"})
        msp.add_line((cx, y_bot), (cx + 2.4, y_top + 1.0), dxfattribs={"layer": "EQUIP"})
        msp.add_text(label, dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 2.3}).set_placement(
            (cx + 4.2, 0.5 * (y_top + y_bot) - 1.0)
        )

    def _draw_coil(cx: float, y_top: float, y_bot: float, label: str, half_w: float = 5.5) -> None:
        msp.add_lwpolyline(
            [(cx - half_w, y_bot), (cx + half_w, y_bot), (cx + half_w, y_top), (cx - half_w, y_top), (cx - half_w, y_bot)],
            dxfattribs={"layer": "EQUIP"},
        )
        msp.add_text(label, dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 2.3}).set_placement(
            (cx + half_w + 1.5, 0.5 * (y_top + y_bot) - 1.1)
        )

    # DL/T 5136 standard anti-pumping & HQ/TQ coil-continuity supervision schematic:
    # 0) TWJ closing-coil supervision branch (x=46): +KM -> HG(绿灯) -> TWJ(跳位) -> node(75,186) -> TBJ2(常闭) -> QF2(常闭) -> HQ(合闸线圈) -> -KM
    bx_twj = 46.0
    bx_close = 75.0
    msp.add_text("跳位监视", dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 2.5}).set_placement((bx_twj - 8.0, y_pos + 8.0))
    _draw_jdot(bx_twj, y_pos)
    msp.add_line((bx_twj, y_pos), (bx_twj, 224.0), dxfattribs={"layer": "WIRE"})
    _draw_coil(bx_twj, 224.0, 210.0, "HG(绿灯)", half_w=4.0)
    msp.add_line((bx_twj, 210.0), (bx_twj, 200.0), dxfattribs={"layer": "WIRE"})
    _draw_coil(bx_twj, 200.0, 188.0, "TWJ(跳位)", half_w=4.0)
    msp.add_line((bx_twj, 188.0), (bx_twj, 186.0), dxfattribs={"layer": "WIRE"})
    msp.add_line((bx_twj, 186.0), (bx_close, 186.0), dxfattribs={"layer": "WIRE"})

    # 1) Closing branch (x=75): +KM -> SA(1-3) -> TBJ2(NC anti-pumping block) -> QF2(NC) -> HQ -> -KM
    msp.add_text("合闸回路", dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 2.8}).set_placement((bx_close - 10.0, y_pos + 8.0))
    _draw_jdot(bx_close, y_pos)
    msp.add_line((bx_close, y_pos), (bx_close, 222.0), dxfattribs={"layer": "WIRE"})
    _draw_no_contact(bx_close, 222.0, 210.0, "SA(1-3)")
    msp.add_line((bx_close, 210.0), (bx_close, 198.0), dxfattribs={"layer": "WIRE"})
    _draw_jdot(bx_close, 198.0)
    msp.add_line((bx_close, 198.0), (bx_close, 186.0), dxfattribs={"layer": "WIRE"})
    _draw_jdot(bx_close, 186.0)
    msp.add_line((bx_close, 186.0), (bx_close, 184.0), dxfattribs={"layer": "WIRE"})
    _draw_nc_contact(bx_close, 184.0, 174.0, "TBJ2(常闭)")
    msp.add_line((bx_close, 174.0), (bx_close, 152.0), dxfattribs={"layer": "WIRE"})
    _draw_nc_contact(bx_close, 152.0, 142.0, "QF2(常闭)")
    msp.add_line((bx_close, 142.0), (bx_close, 112.0), dxfattribs={"layer": "WIRE"})
    _draw_coil(bx_close, 112.0, 94.0, "HQ(合闸线圈)")
    msp.add_line((bx_close, 94.0), (bx_close, y_neg), dxfattribs={"layer": "WIRE"})
    _draw_jdot(bx_close, y_neg)

    # 2) Anti-pumping voltage holding branch (x=135): cross-connected below SA(1-3) -> TBJ1(NO self-hold) -> TBJ-U -> -KM
    bx_hold = 135.0
    msp.add_text("防跳保持", dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 2.8}).set_placement((bx_hold - 12.0, y_pos + 8.0))
    msp.add_line((bx_close, 198.0), (bx_hold, 198.0), dxfattribs={"layer": "WIRE"})
    msp.add_line((bx_hold, 198.0), (bx_hold, 176.0), dxfattribs={"layer": "WIRE"})
    _draw_no_contact(bx_hold, 176.0, 164.0, "TBJ1(自保持)")
    msp.add_line((bx_hold, 164.0), (bx_hold, 112.0), dxfattribs={"layer": "WIRE"})
    _draw_coil(bx_hold, 112.0, 94.0, "TBJ-U(电压)")
    msp.add_line((bx_hold, 94.0), (bx_hold, y_neg), dxfattribs={"layer": "WIRE"})
    _draw_jdot(bx_hold, y_neg)

    # 3) Tripping branch (x=195): +KM -> SA(5-7)/保护TJ -> TBJ-I(current startup coil in series) -> QF1(NO) -> TQ -> -KM
    bx_trip = 195.0
    msp.add_text("跳闸回路", dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 2.8}).set_placement((bx_trip - 12.0, y_pos + 8.0))
    _draw_jdot(bx_trip, y_pos)
    msp.add_line((bx_trip, y_pos), (bx_trip, 222.0), dxfattribs={"layer": "WIRE"})
    _draw_no_contact(bx_trip, 222.0, 210.0, "SA(5-7)/保护TJ")
    msp.add_line((bx_trip, 210.0), (bx_trip, 186.0), dxfattribs={"layer": "WIRE"})
    _draw_coil(bx_trip, 186.0, 170.0, "TBJ-I(电流)")
    msp.add_line((bx_trip, 170.0), (bx_trip, 160.0), dxfattribs={"layer": "WIRE"})
    _draw_jdot(bx_trip, 160.0)
    msp.add_line((bx_trip, 160.0), (bx_trip, 152.0), dxfattribs={"layer": "WIRE"})
    _draw_no_contact(bx_trip, 152.0, 140.0, "QF1(常开)")
    msp.add_line((bx_trip, 140.0), (bx_trip, 112.0), dxfattribs={"layer": "WIRE"})
    _draw_coil(bx_trip, 112.0, 94.0, "TQ(跳闸线圈)")
    msp.add_line((bx_trip, 94.0), (bx_trip, y_neg), dxfattribs={"layer": "WIRE"})
    _draw_jdot(bx_trip, y_neg)

    # 4) HWJ tripping-coil supervision branch (x=238): +KM -> HR(红灯) -> HWJ(合位) -> node(195,160) -> QF1(常开) -> TQ(跳闸线圈) -> -KM
    bx_hwj = 238.0
    msp.add_text("合位监视", dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 2.5}).set_placement((bx_hwj - 10.0, y_pos + 8.0))
    _draw_jdot(bx_hwj, y_pos)
    msp.add_line((bx_hwj, y_pos), (bx_hwj, 220.0), dxfattribs={"layer": "WIRE"})
    _draw_coil(bx_hwj, 220.0, 206.0, "HR(红灯)", half_w=4.2)
    msp.add_line((bx_hwj, 206.0), (bx_hwj, 188.0), dxfattribs={"layer": "WIRE"})
    _draw_coil(bx_hwj, 188.0, 174.0, "HWJ(合位)", half_w=4.2)
    msp.add_line((bx_hwj, 174.0), (bx_hwj, 160.0), dxfattribs={"layer": "WIRE"})
    msp.add_line((bx_hwj, 160.0), (bx_trip, 160.0), dxfattribs={"layer": "WIRE"})

    # Bottom-right title block: [230..410, 10..46] (top at y = 46.0 mm)
    tbx, tby, tb_h = W - 190.0, 10.0, 36.0
    tb_top = tby + tb_h

    # Right-side Terminal Strip Schedule: dynamically sized in Y in [52..274] (strictly >= 6mm above title block!)
    n_terms = len(rows)
    if n_terms <= 22:
        ncols = 1
        tx0, tw = 285.0, 118.0
    elif n_terms <= 56:
        ncols = 2
        tx0, tw = 272.0, 134.0
    else:
        ncols = 3
        tx0, tw = 268.0, 138.0

    rows_per_col = max(1, math.ceil(n_terms / ncols))
    min_sched_y = tb_top + 6.0  # 52.0 mm, strictly clear above title block y=46.0
    max_sched_top = 274.0       # leaves [274..285] for schedule header title inside y=287 inner border
    max_box_h = max_sched_top - min_sched_y
    row_h = min(14.0, max_box_h / float(rows_per_col + 1))
    total_h = float(rows_per_col + 1) * row_h
    ty0 = max(min_sched_y, 62.0 if (62.0 + total_h <= max_sched_top) else (max_sched_top - total_h))

    col_gap = 3.0 if ncols > 1 else 0.0
    sub_w = (tw - col_gap * float(ncols - 1)) / float(ncols)
    hdr_txt_h = min(2.7, max(1.35, 0.36 * row_h))
    cell_txt_h = min(2.4, max(1.20, 0.33 * row_h))
    pin_r = min(1.1, max(0.45, 0.12 * row_h))

    msp.add_text(
        f"端子排接线表 (1XD, 共{n_terms}端子)",
        dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 3.4},
    ).set_placement((tx0 + 8.0, ty0 + total_h + 3.2))

    # Proportional column splits inside each sub-table: [0..0.19, 0.19..0.38, 0.38..0.83, 0.83..1.0]
    r_c1, r_c2, r_c3 = 0.19, 0.38, 0.83

    for c_idx in range(ncols):
        sx0 = tx0 + float(c_idx) * (sub_w + col_gap)
        msp.add_lwpolyline(
            [(sx0, ty0), (sx0 + sub_w, ty0), (sx0 + sub_w, ty0 + total_h), (sx0, ty0 + total_h), (sx0, ty0)],
            dxfattribs={"layer": "TERMINAL"},
        )
        for frac in (r_c1, r_c2, r_c3):
            cx_line = sx0 + frac * sub_w
            msp.add_line((cx_line, ty0), (cx_line, ty0 + total_h), dxfattribs={"layer": "TERMINAL"})

        y_hdr_sep = ty0 + total_h - row_h
        msp.add_line((sx0, y_hdr_sep), (sx0 + sub_w, y_hdr_sep), dxfattribs={"layer": "TERMINAL"})
        hy = y_hdr_sep + 0.30 * row_h
        headers = [
            ("端子号", sx0 + 0.02 * sub_w),
            ("回路", sx0 + (r_c1 + 0.02) * sub_w),
            ("去向说明", sx0 + (r_c2 + 0.02) * sub_w),
            ("线号", sx0 + (r_c3 + 0.02) * sub_w),
        ]
        for htxt, hx in headers:
            msp.add_text(htxt, dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": round(hdr_txt_h, 2)}).set_placement((hx, hy))

    for idx_row, (tno, cname, desc, wno) in enumerate(rows):
        c_idx = idx_row // rows_per_col
        r_idx = idx_row % rows_per_col
        sx0 = tx0 + float(c_idx) * (sub_w + col_gap)
        ry = ty0 + total_h - float(r_idx + 2) * row_h
        if r_idx < rows_per_col - 1:
            msp.add_line((sx0, ry), (sx0 + sub_w, ry), dxfattribs={"layer": "TERMINAL"})
        msp.add_circle((sx0 + (r_c1 - 0.02) * sub_w, ry + 0.5 * row_h), pin_r, dxfattribs={"layer": "TERMINAL"})
        ty_text = ry + 0.30 * row_h
        max_desc_chars = max(6, int((r_c3 - r_c2) * sub_w / max(cell_txt_h * 0.95, 1.0)))
        desc_fit = desc if len(desc) <= max_desc_chars else (desc[: max_desc_chars - 1] + "…")
        msp.add_text(tno, dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": round(cell_txt_h, 2)}).set_placement((sx0 + 0.015 * sub_w, ty_text))
        msp.add_text(cname, dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": round(cell_txt_h, 2)}).set_placement((sx0 + (r_c1 + 0.015) * sub_w, ty_text))
        msp.add_text(desc_fit, dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": round(cell_txt_h, 2)}).set_placement((sx0 + (r_c2 + 0.015) * sub_w, ty_text))
        msp.add_text(wno, dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": round(cell_txt_h, 2)}).set_placement((sx0 + (r_c3 + 0.02) * sub_w, ty_text))

    # Bottom-right title block (180 x 36)
    msp.add_lwpolyline([(tbx, tby), (W - 10.0, tby), (W - 10.0, tb_top), (tbx, tb_top), (tbx, tby)], dxfattribs={"layer": "FRAME"})
    msp.add_line((tbx, tby + 18.0), (W - 10.0, tby + 18.0), dxfattribs={"layer": "FRAME"})
    msp.add_text(f"图名: {bay_name}二次控制及端子排图", dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 3.2}).set_placement((tbx + 6.0, tby + 24.0))
    msp.add_text(f"图号: {drawing_no}   控制电压: DC{dc_v}V   图幅: A3", dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 2.8}).set_placement((tbx + 6.0, tby + 6.5))

    doc.saveas(out_path)
    reopened = ezdxf.readfile(out_path)
    auditor = reopened.audit()

    return {
        "status": "passed" if len(auditor.errors) == 0 else "failed",
        "dxf_path": str(out_path),
        "bay_name": bay_name,
        "dc_voltage_v": dc_v,
        "terminal_count": n_terms,
        "row_height_mm": round(row_h, 3),
        "schedule_columns": ncols,
        "terminal_bbox_mm": [round(tx0, 2), round(ty0, 2), round(tx0 + tw, 2), round(ty0 + total_h, 2)],
        "title_block_bbox_mm": [round(tbx, 2), round(tby, 2), round(W - 10.0, 2), round(tb_top, 2)],
        "entity_count": len(list(reopened.modelspace())),
        "audit_error_count": len(auditor.errors),
        "anti_pumping_standard": "DL/T 5136",
        "anti_pumping_topology": {
            "closing_branch": ["SA(1-3)", "TBJ2(常闭)", "QF2(常闭)", "HQ(合闸线圈)"],
            "holding_branch": ["SA(1-3)", "TBJ1(自保持)", "TBJ-U(电压)"],
            "tripping_branch": ["SA(5-7)/保护TJ", "TBJ-I(电流)", "QF1(常开)", "TQ(跳闸线圈)"],
            "twj_supervision_branch": ["HG(绿灯)", "TWJ(跳位)", "TBJ2(常闭)", "QF2(常闭)", "HQ(合闸线圈)"],
            "hwj_supervision_branch": ["HR(红灯)", "HWJ(合位)", "QF1(常开)", "TQ(跳闸线圈)"],
            "supervision_branch": [
                "TWJ回路: HG(绿灯) -> TWJ(跳位) -> TBJ2(常闭) -> QF2(常闭) -> HQ(合闸线圈)",
                "HWJ回路: HR(红灯) -> HWJ(合位) -> QF1(常开) -> TQ(跳闸线圈)",
            ],
        },
    }
