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

from cad_skill_core.dxf_metadata import save_dxf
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
    raw_tr_hv = spec.get("transformer_hv_rated_kv", spec.get("transformer_hv_kv"))
    u_tr_hv = float(raw_tr_hv) if raw_tr_hv is not None else u_hv
    raw_tr_lv = spec.get("transformer_lv_rated_kv", spec.get("transformer_lv_kv"))
    if raw_tr_lv is not None:
        u_tr_lv = float(raw_tr_lv)
    else:
        # Standard 0.38 kV LV distribution network uses 0.40 kV rated transformer LV winding per GB/T 6451 & IEC 60909-0 §3.3.1 Eq. (4)
        u_tr_lv = 0.40 if abs(u_lv - 0.38) <= 1e-4 else u_lv
    s_sys_max = float(
        spec.get(
            "system_short_circuit_mva",
            spec.get("hv_sc_mva", spec.get("hv_max_sc_mva", spec.get("sc_mva", 3500.0))),
        )
    )
    raw_min_sc = spec.get(
        "system_min_short_circuit_mva",
        spec.get("hv_min_sc_mva", spec.get("min_sc_mva")),
    )
    s_sys = float(raw_min_sc) if (eff_mode == "min" and raw_min_sc is not None) else s_sys_max
    xr_sys = float(spec.get("system_x_over_r", 12.0))
    s_tr = float(spec.get("transformer_mva", 50.0))
    uk_pct = float(
        spec.get(
            "transformer_uk_pct",
            spec.get("uk_pct", spec.get("uk_percent", spec.get("transformer_uk_percent", 10.5))),
        )
    )
    explicit_ur_raw = spec.get("transformer_ur_pct", spec.get("ur_pct", spec.get("ur_percent")))
    explicit_pk_raw = spec.get("transformer_load_loss_kw", spec.get("load_loss_kw"))
    raw_par = spec.get("parallel_transformers", 1)
    if isinstance(raw_par, bool):
        raise ValueError(f"parallel_transformers must be a positive integer, got {raw_par!r}")
    if isinstance(raw_par, int):
        n_par_raw = raw_par
    elif isinstance(raw_par, float):
        if not math.isfinite(raw_par) or not raw_par.is_integer():
            raise ValueError(f"parallel_transformers must be a positive integer, got {raw_par!r}")
        n_par_raw = int(raw_par)
    elif isinstance(raw_par, str):
        s_par = raw_par.strip()
        try:
            f_par = float(s_par)
        except ValueError as exc:
            raise ValueError(f"parallel_transformers must be a positive integer, got {raw_par!r}") from exc
        if not math.isfinite(f_par) or not f_par.is_integer() or "." in s_par:
            raise ValueError(f"parallel_transformers must be a positive integer, got {raw_par!r}")
        n_par_raw = int(f_par)
    else:
        raise ValueError(f"parallel_transformers must be a positive integer, got {raw_par!r}")
    t_clear = float(
        spec.get(
            "fault_clearing_time_s",
            spec.get("clearing_time_s", spec.get("tk_s", 0.5)),
        )
    )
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
        ("system_short_circuit_mva", s_sys_max),
        ("effective_short_circuit_mva", s_sys),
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
    # IEC 60909-0 §3.3.1 Eq. (4): transformer impedance uses rated LV winding voltage U_rTLV^2 / S_rT
    r_tr_lv = kt * (ur_pct / 100.0) * (u_tr_lv * u_tr_lv / s_tr) / n_par
    x_tr_lv = kt * (ux_pct / 100.0) * (u_tr_lv * u_tr_lv / s_tr) / n_par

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

    # Switchgear breaking, dynamic peak, and thermal stability MUST always be checked against governing
    # maximum short-circuit duty (Ik''_max, ip_max, I^2*t_max), even when fault_mode="min" is requested!
    z_sys_hv_gov = (c_max_hv * u_hv * u_hv) / s_sys_max
    z_sys_lv_gov = z_sys_hv_gov / (tr_ratio * tr_ratio)
    r_sys_lv_gov = z_sys_lv_gov / math.sqrt(1.0 + xr_sys * xr_sys)
    x_sys_lv_gov = r_sys_lv_gov * xr_sys
    z_tot_lv_gov = math.hypot(r_sys_lv_gov + r_tr_lv, x_sys_lv_gov + x_tr_lv)

    ik_hv_max = max(ik_hv_ka, (c_max_hv * u_hv) / (math.sqrt(3.0) * z_sys_hv_gov))
    ip_hv_max = kappa_hv * math.sqrt(2.0) * ik_hv_max
    ith_hv_max = ik_hv_max * math.sqrt(m_hv + n_hv)
    i2t_hv_max = (ik_hv_max**2) * (m_hv + n_hv) * t_clear

    ik_lv_max = max(ik_lv_ka, (c_max_lv * u_lv) / (math.sqrt(3.0) * z_tot_lv_gov))
    ip_lv_max = kappa_lv * math.sqrt(2.0) * ik_lv_max
    ith_lv_max = ik_lv_max * math.sqrt(m_lv + n_lv)
    i2t_lv_max = (ik_lv_max**2) * (m_lv + n_lv) * t_clear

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
        *,
        mode_ik_ka: float,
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
            "governing_fault_mode": "max",
            "evaluated_mode_ik_ka": round(mode_ik_ka, 3),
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

    hv_check = _verify_breaker(
        "HV",
        ik_hv_max,
        ip_hv_max,
        ith_hv_max,
        m_hv,
        n_hv,
        i2t_hv_max,
        spec.get("hv_breaker"),
        40.0,
        mode_ik_ka=ik_hv_ka,
    )
    lv_check = _verify_breaker(
        "LV",
        ik_lv_max,
        ip_lv_max,
        ith_lv_max,
        m_lv,
        n_lv,
        i2t_lv_max,
        spec.get("lv_breaker"),
        31.5,
        mode_ik_ka=ik_lv_ka,
    )
    overall_passed = hv_check["passed"] and lv_check["passed"]

    return {
        "standard": "IEC 60909 / DL/T 5222",
        "status": "passed" if overall_passed else "failed",
        "fault_mode": eff_mode,
        "transformer_hv_rated_kv": round(u_tr_hv, 4),
        "transformer_lv_rated_kv": round(u_tr_lv, 4),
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
            "ik_max_ka": round(ik_hv_max, 3),
            "kappa": round(kappa_hv, 4),
            "ip_peak_ka": round(ip_hv_ka, 3),
            "ip_max_ka": round(ip_hv_max, 3),
            "sk_mva": round(sk_hv_mva, 2),
            "thermal_m": round(m_hv, 4),
            "thermal_n": round(n_hv, 4),
            "ith_thermal_ka": round(ith_hv_ka, 3),
            "thermal_i2t_ka2s": round(i2t_hv, 2),
        },
        "lv_fault_k2": {
            "voltage_kv": u_lv,
            "transformer_lv_rated_kv": round(u_tr_lv, 4),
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
            "ik_max_ka": round(ik_lv_max, 3),
            "kappa": round(kappa_lv, 4),
            "ip_peak_ka": round(ip_lv_ka, 3),
            "ip_max_ka": round(ip_lv_max, 3),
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
    # 0) TWJ closing-coil supervision branch (x=46):
    #    +KM -> HG(绿灯) -> TWJ(跳位) -> node(75,162) [BELOW TBJ2(常闭), isolated from TBJ1->TBJ-U!] -> DL/QF2(常闭) -> HQ(合闸线圈) -> -KM
    bx_twj = 46.0
    bx_close = 75.0
    msp.add_text("跳位监视", dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 2.5}).set_placement((bx_twj - 8.0, y_pos + 8.0))
    _draw_jdot(bx_twj, y_pos)
    msp.add_line((bx_twj, y_pos), (bx_twj, 224.0), dxfattribs={"layer": "WIRE"})
    _draw_coil(bx_twj, 224.0, 210.0, "HG(绿灯)", half_w=4.0)
    msp.add_line((bx_twj, 210.0), (bx_twj, 200.0), dxfattribs={"layer": "WIRE"})
    _draw_coil(bx_twj, 200.0, 188.0, "TWJ(跳位)", half_w=4.0)
    msp.add_line((bx_twj, 188.0), (bx_twj, 162.0), dxfattribs={"layer": "WIRE"})
    msp.add_line((bx_twj, 162.0), (bx_close, 162.0), dxfattribs={"layer": "WIRE"})

    # 1) Closing branch (x=75): +KM -> SA(1-3) -> TBJ2(NC anti-pumping block) -> node(75,162) -> DL/QF2(NC) -> HQ -> -KM
    msp.add_text("合闸回路", dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 2.8}).set_placement((bx_close - 10.0, y_pos + 8.0))
    _draw_jdot(bx_close, y_pos)
    msp.add_line((bx_close, y_pos), (bx_close, 222.0), dxfattribs={"layer": "WIRE"})
    _draw_no_contact(bx_close, 222.0, 210.0, "SA(1-3)")
    msp.add_line((bx_close, 210.0), (bx_close, 198.0), dxfattribs={"layer": "WIRE"})
    _draw_jdot(bx_close, 198.0)
    msp.add_line((bx_close, 198.0), (bx_close, 184.0), dxfattribs={"layer": "WIRE"})
    _draw_nc_contact(bx_close, 184.0, 174.0, "TBJ2(常闭)")
    msp.add_line((bx_close, 174.0), (bx_close, 162.0), dxfattribs={"layer": "WIRE"})
    _draw_jdot(bx_close, 162.0)
    msp.add_line((bx_close, 162.0), (bx_close, 152.0), dxfattribs={"layer": "WIRE"})
    _draw_nc_contact(bx_close, 152.0, 142.0, "DL/QF2(常闭)")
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
    if "CAD_TITLEBLOCK" not in doc.appids:
        doc.appids.add("CAD_TITLEBLOCK")
    msp.add_lwpolyline([(tbx, tby), (W - 10.0, tby), (W - 10.0, tb_top), (tbx, tb_top), (tbx, tby)], dxfattribs={"layer": "FRAME"})
    msp.add_line((tbx, tby + 18.0), (W - 10.0, tby + 18.0), dxfattribs={"layer": "FRAME"})
    tb_t1 = msp.add_text(f"图名: {bay_name}二次控制及端子排图", dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 3.2})
    tb_t1.set_placement((tbx + 6.0, tby + 24.0))
    tb_t1.set_xdata("CAD_TITLEBLOCK", [(1000, "TITLEBLOCK_FIELD")])
    tb_t2 = msp.add_text(f"图号: {drawing_no}   控制电压: DC{dc_v}V   图幅: A3", dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 2.8})
    tb_t2.set_placement((tbx + 6.0, tby + 6.5))
    tb_t2.set_xdata("CAD_TITLEBLOCK", [(1000, "TITLEBLOCK_FIELD")])

    save_dxf(doc, out_path)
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
            "closing_branch": ["SA(1-3)", "TBJ2(常闭)", "DL/QF2(常闭)", "HQ(合闸线圈)"],
            "holding_branch": ["SA(1-3)", "TBJ1(自保持)", "TBJ-U(电压)"],
            "tripping_branch": ["SA(5-7)/保护TJ", "TBJ-I(电流)", "QF1(常开)", "TQ(跳闸线圈)"],
            "twj_supervision_branch": ["HG(绿灯)", "TWJ(跳位)", "DL/QF2(常闭)", "HQ(合闸线圈)"],
            "hwj_supervision_branch": ["HR(红灯)", "HWJ(合位)", "QF1(常开)", "TQ(跳闸线圈)"],
            "supervision_branch": [
                "TWJ回路: HG(绿灯) -> TWJ(跳位) -> DL/QF2(常闭) -> HQ(合闸线圈) (接入TBJ2常闭下方节点，与TBJ1->TBJ-U防跳保持回路彻底隔离)",
                "HWJ回路: HR(红灯) -> HWJ(合位) -> QF1(常开) -> TQ(跳闸线圈)",
            ],
        },
    }


_IEC60255_CURVE_CONSTANTS: dict[str, tuple[str, float, float]] = {
    "si": ("SI", 0.14, 0.02),
    "standard_inverse": ("SI", 0.14, 0.02),
    "standard-inverse": ("SI", 0.14, 0.02),
    "normal_inverse": ("SI", 0.14, 0.02),
    "iec_si": ("SI", 0.14, 0.02),
    "标准反时限": ("SI", 0.14, 0.02),
    "一般反时限": ("SI", 0.14, 0.02),
    "vi": ("VI", 13.5, 1.0),
    "very_inverse": ("VI", 13.5, 1.0),
    "very-inverse": ("VI", 13.5, 1.0),
    "iec_vi": ("VI", 13.5, 1.0),
    "非常反时限": ("VI", 13.5, 1.0),
    "ei": ("EI", 80.0, 2.0),
    "extremely_inverse": ("EI", 80.0, 2.0),
    "extremely-inverse": ("EI", 80.0, 2.0),
    "iec_ei": ("EI", 80.0, 2.0),
    "极端反时限": ("EI", 80.0, 2.0),
    "lti": ("LTI", 120.0, 1.0),
    "long_time_inverse": ("LTI", 120.0, 1.0),
    "long-time-inverse": ("LTI", 120.0, 1.0),
    "iec_lti": ("LTI", 120.0, 1.0),
    "长延时反时限": ("LTI", 120.0, 1.0),
}


def _resolve_iec60255_curve(raw_curve: Any) -> tuple[str, float, float]:
    key = str(raw_curve if raw_curve is not None else "SI").strip().lower().replace(" ", "_")
    hit = _IEC60255_CURVE_CONSTANTS.get(key) or _IEC60255_CURVE_CONSTANTS.get(str(raw_curve or "").strip())
    if hit is None:
        raise ValueError(
            f"unsupported IEC 60255 curve {raw_curve!r}; supported: SI (标准反时限), VI (非常反时限), EI (极端反时限), LTI (长延时反时限)"
        )
    return hit


def _parse_ct_ratio_multiplier(relay_cfg: Mapping[str, Any]) -> float:
    raw_ct = relay_cfg.get("ct_ratio")
    if raw_ct is not None:
        if isinstance(raw_ct, (int, float)):
            val = float(raw_ct)
            if not math.isfinite(val) or val <= 0.0:
                raise ValueError(f"ct_ratio must be positive, got {raw_ct!r}")
            return val
        s_ct = str(raw_ct).strip()
        if "/" in s_ct:
            p_str, s_str = s_ct.split("/", 1)
            cp = float(p_str.strip())
            cs = float(s_str.strip())
            if not (math.isfinite(cp) and math.isfinite(cs) and cp > 0.0 and cs > 0.0):
                raise ValueError(f"invalid ct_ratio {raw_ct!r}")
            return cp / cs
        val = float(s_ct)
        if not math.isfinite(val) or val <= 0.0:
            raise ValueError(f"ct_ratio must be positive, got {raw_ct!r}")
        return val
    ct_prim = relay_cfg.get("ct_primary_a")
    ct_sec = relay_cfg.get("ct_secondary_a", 5.0)
    if ct_prim is not None:
        cp_f, cs_f = float(ct_prim), float(ct_sec)
        if not (math.isfinite(cp_f) and math.isfinite(cs_f) and cp_f > 0.0 and cs_f > 0.0):
            raise ValueError(f"invalid CT primary/secondary ratings: {ct_prim!r}/{ct_sec!r}")
        return cp_f / cs_f
    return 1.0


def _normalize_relay_stage(raw_relay: Mapping[str, Any], idx: int, default_pickup_a: float) -> dict[str, Any]:
    if not isinstance(raw_relay, Mapping):
        raise ValueError(f"relay[{idx}] must be a mapping, got {type(raw_relay).__name__}")
    rid = str(raw_relay.get("id") or raw_relay.get("name") or f"R{idx + 1}").strip()
    rname = str(raw_relay.get("name") or rid).strip()
    curve_code, k_const, alpha_const = _resolve_iec60255_curve(
        raw_relay.get("curve", raw_relay.get("curve_type", "SI"))
    )
    raw_tms = raw_relay.get(
        "tms",
        raw_relay.get("time_dial", raw_relay.get("tds", raw_relay.get("time_multiplier", 0.20 + 0.15 * idx))),
    )
    tms = float(raw_tms)
    if not math.isfinite(tms) or tms <= 0.0:
        raise ValueError(f"relay {rid!r} tms must be finite and positive, got {raw_tms!r}")

    ct_mult = _parse_ct_ratio_multiplier(raw_relay)
    pickup_a: float | None = None
    for k_a in ("pickup_current_a", "pickup_a", "i_pickup_a", "i_set_a", "is_a"):
        if raw_relay.get(k_a) is not None:
            pickup_a = float(raw_relay[k_a])
            break
    if pickup_a is None:
        for k_ka in ("pickup_current_ka", "pickup_ka", "i_pickup_ka", "is_ka"):
            if raw_relay.get(k_ka) is not None:
                pickup_a = float(raw_relay[k_ka]) * 1000.0
                break
    if pickup_a is None:
        for k_sec in ("pickup_secondary_a", "i_set_sec_a", "secondary_pickup_a"):
            if raw_relay.get(k_sec) is not None:
                pickup_a = float(raw_relay[k_sec]) * ct_mult
                break
    if pickup_a is None:
        pickup_a = default_pickup_a
    if not math.isfinite(pickup_a) or pickup_a <= 0.0:
        raise ValueError(f"relay {rid!r} pickup current must be finite and positive, got {pickup_a!r}")

    inst_a: float | None = None
    for k_ia in ("instantaneous_pickup_a", "i_inst_a", "high_set_a"):
        if raw_relay.get(k_ia) is not None:
            inst_a = float(raw_relay[k_ia])
            break
    if inst_a is None:
        for k_ika in ("instantaneous_pickup_ka", "i_inst_ka", "high_set_ka"):
            if raw_relay.get(k_ika) is not None:
                inst_a = float(raw_relay[k_ika]) * 1000.0
                break
    if inst_a is not None and (not math.isfinite(inst_a) or inst_a <= 0.0):
        raise ValueError(f"relay {rid!r} instantaneous pickup must be positive, got {inst_a!r}")
    raw_inst_delay = raw_relay.get(
        "instantaneous_delay_s",
        raw_relay.get("instantaneous_time_s", raw_relay.get("t_inst_s", 0.04)),
    )
    inst_delay_s = float(raw_inst_delay)
    if not math.isfinite(inst_delay_s) or inst_delay_s < 0.0:
        raise ValueError(f"relay {rid!r} instantaneous_delay_s must be non-negative, got {inst_delay_s!r}")

    role_raw = str(raw_relay.get("role") or "").strip().lower()
    return {
        "id": rid,
        "name": rname,
        "role": role_raw,
        "curve": curve_code,
        "k_constant": k_const,
        "alpha_exponent": alpha_const,
        "tms": tms,
        "pickup_current_a": pickup_a,
        "pickup_current_ka": pickup_a / 1000.0,
        "ct_multiplier": ct_mult,
        "instantaneous_pickup_a": inst_a,
        "instantaneous_delay_s": inst_delay_s,
    }


def _iec60255_operating_time_s(relay: Mapping[str, Any], fault_current_a: float) -> float:
    m_ratio = fault_current_a / float(relay["pickup_current_a"])
    if m_ratio <= 1.0 + 1e-9:
        t_idmt = float("inf")
    else:
        denom = (m_ratio ** float(relay["alpha_exponent"])) - 1.0
        t_idmt = float("inf") if denom <= 1e-12 else (float(relay["tms"]) * float(relay["k_constant"]) / denom)
    inst_a = relay.get("instantaneous_pickup_a")
    if inst_a is not None and fault_current_a >= float(inst_a) - 1e-6:
        return min(t_idmt, float(relay["instantaneous_delay_s"]))
    return t_idmt


def evaluate_iec60255_relay_coordination(spec: Mapping[str, Any]) -> dict[str, Any]:
    """Evaluate IEC 60255-151 Time-Current Coordination (TCC) grading across series overcurrent relays.

    Supports Standard Inverse (`SI`), Very Inverse (`VI`), Extremely Inverse (`EI`), and Long-Time Inverse (`LTI`)
    characteristics (`t(I) = TMS * k / ((I / I_p)^alpha - 1)`), checking grading margin `Δt = t_upstream - t_downstream >= CTI`
    (default `0.30 s`) at both maximum and minimum fault currents (explicit or auto-computed via dual-mode IEC 60909)
    and synthesizing exact analytical `TMS` tuning recommendations.
    """
    if not isinstance(spec, Mapping):
        raise ValueError(f"spec must be a mapping, got {type(spec).__name__}")

    cti_s = float(
        spec.get("cti_s", spec.get("required_cti_s", spec.get("coordination_time_interval_s", 0.30)))
    )
    if not math.isfinite(cti_s) or cti_s <= 0.0:
        raise ValueError(f"cti_s must be finite and positive, got {cti_s}")

    # Resolve ordered relay stages [downstream -> ... -> upstream]
    raw_relays = spec.get("relays")
    stages_in: list[Mapping[str, Any]] = []
    if raw_relays is not None:
        if isinstance(raw_relays, (str, bytes)) or not isinstance(raw_relays, Sequence) or len(raw_relays) < 2:
            raise ValueError("relays must be a sequence of at least 2 relay configurations")
        stages_in = list(raw_relays)
    else:
        down_r = spec.get("downstream_relay", spec.get("downstream", spec.get("feeder_relay")))
        up_r = spec.get("upstream_relay", spec.get("upstream", spec.get("incomer_relay")))
        if down_r is not None and up_r is not None:
            stages_in = [down_r, up_r]
        else:
            stages_in = [
                {"id": "R-FEEDER", "name": "10kV馈线过流保护", "role": "downstream", "curve": "SI", "pickup_current_a": 300.0, "tms": 0.15},
                {"id": "R-INCOMER", "name": "10kV进线后备保护", "role": "upstream", "curve": "SI", "pickup_current_a": 900.0, "tms": 0.32},
            ]

    relays = [
        _normalize_relay_stage(r, idx, default_pickup_a=300.0 * (2.5**idx))
        for idx, r in enumerate(stages_in)
    ]

    # Honor explicit upstream->downstream role/name ordering if caller listed incomer first and feeder last
    up_tokens = ("upstream", "incomer", "source", "main", "进线", "上级", "主变")
    dn_tokens = ("downstream", "feeder", "load", "branch", "出线", "馈线", "下级")
    first_tag = f"{relays[0]['role']} {relays[0]['name']} {relays[0]['id']}".lower()
    last_tag = f"{relays[-1]['role']} {relays[-1]['name']} {relays[-1]['id']}".lower()
    if (
        spec.get("downstream_first") is False
        or (
            spec.get("downstream_first") is None
            and any(t in first_tag for t in up_tokens)
            and any(t in last_tag for t in dn_tokens)
            and not any(t in first_tag for t in dn_tokens)
        )
    ):
        relays.reverse()

    # Resolve max and min fault currents (primary A), coupling to IEC 60909 when explicit fault currents are omitted
    def _read_current_a(ka_keys: Sequence[str], a_keys: Sequence[str]) -> float | None:
        for kk in ka_keys:
            if spec.get(kk) is not None:
                return float(spec[kk]) * 1000.0
        for ka in a_keys:
            if spec.get(ka) is not None:
                return float(spec[ka])
        return None

    ik_max_a = _read_current_a(
        ("max_fault_current_ka", "ik_max_ka", "fault_current_max_ka", "fault_current_ka"),
        ("max_fault_current_a", "ik_max_a", "fault_current_max_a", "fault_current_a"),
    )
    ik_min_a = _read_current_a(
        ("min_fault_current_ka", "ik_min_ka", "fault_current_min_ka"),
        ("min_fault_current_a", "ik_min_a", "fault_current_min_a"),
    )

    sc_coupled: dict[str, Any] | None = None
    fault_bus = str(spec.get("fault_bus", "LV")).strip().upper()
    bus_key = "hv_fault_k1" if fault_bus == "HV" else "lv_fault_k2"
    sc_src = spec.get("short_circuit_spec") if isinstance(spec.get("short_circuit_spec"), Mapping) else spec.get("short_circuit")
    has_sc_keys = isinstance(sc_src, Mapping) or any(
        k in spec for k in ("hv_voltage_kv", "lv_voltage_kv", "transformer_mva", "system_short_circuit_mva")
    )
    if ik_max_a is None or ik_min_a is None:
        if has_sc_keys or ik_max_a is None:
            sc_input = dict(sc_src) if isinstance(sc_src, Mapping) else {
                k: v for k, v in spec.items() if k not in {"fault_mode", "relays"}
            }
            sc_max_res = compute_short_circuit_and_breaker_check(sc_input, fault_mode="max")
            sc_min_res = compute_short_circuit_and_breaker_check(sc_input, fault_mode="min")
            two_phase_factor = (math.sqrt(3.0) / 2.0) if bool(spec.get("two_phase_min_fault", False)) else 1.0
            if ik_max_a is None:
                ik_max_a = float(sc_max_res[bus_key]["ik_initial_ka"]) * 1000.0
            if ik_min_a is None:
                ik_min_a = float(sc_min_res[bus_key]["ik_initial_ka"]) * 1000.0 * two_phase_factor
            sc_coupled = {
                "fault_bus": fault_bus,
                "ik_max_3ph_ka": sc_max_res[bus_key]["ik_initial_ka"],
                "ik_min_ka": round(ik_min_a / 1000.0, 3),
            }
        else:
            ik_min_a = 0.85 * ik_max_a

    assert ik_max_a is not None and ik_min_a is not None
    if not (math.isfinite(ik_max_a) and math.isfinite(ik_min_a)) or ik_min_a <= 0.0 or ik_max_a <= 0.0:
        raise ValueError(f"fault currents must be finite and positive, got ik_min_a={ik_min_a}, ik_max_a={ik_max_a}")
    if ik_min_a > ik_max_a + 1e-6:
        raise ValueError(f"min fault current ({ik_min_a:.1f} A) cannot exceed max fault current ({ik_max_a:.1f} A)")

    # Sample log-spaced current grid across [ik_min_a, ik_max_a] for full-interval TCC verification
    n_samples = 15
    if abs(ik_max_a - ik_min_a) <= 1e-6:
        sample_currents_a = [ik_max_a]
    else:
        log_lo, log_hi = math.log(ik_min_a), math.log(ik_max_a)
        sample_currents_a = [
            math.exp(log_lo + (log_hi - log_lo) * (k_s / float(n_samples - 1)))
            for k_s in range(n_samples)
        ]
        sample_currents_a[0] = ik_min_a
        sample_currents_a[-1] = ik_max_a

    pair_evaluations: list[dict[str, Any]] = []
    recommendations: list[dict[str, Any]] = []
    overall_coordinated = True
    global_min_margin_s = float("inf")

    for p_idx in range(len(relays) - 1):
        r_dn = relays[p_idx]
        r_up = relays[p_idx + 1]

        t_dn_max = _iec60255_operating_time_s(r_dn, ik_max_a)
        t_up_max = _iec60255_operating_time_s(r_up, ik_max_a)
        t_dn_min = _iec60255_operating_time_s(r_dn, ik_min_a)
        t_up_min = _iec60255_operating_time_s(r_up, ik_min_a)

        m_dn_min = ik_min_a / r_dn["pickup_current_a"]
        m_up_min = ik_min_a / r_up["pickup_current_a"]
        pickup_sensitive = (m_dn_min > 1.05) and (m_up_min > 1.05) and math.isfinite(t_dn_min) and math.isfinite(t_up_min)

        margin_max_s = (t_up_max - t_dn_max) if (math.isfinite(t_dn_max) and math.isfinite(t_up_max)) else -float("inf")
        margin_min_s = (t_up_min - t_dn_min) if (math.isfinite(t_dn_min) and math.isfinite(t_up_min)) else -float("inf")

        worst_i_a = ik_max_a
        worst_margin_s = margin_max_s
        req_tms_candidates: list[float] = [r_up["tms"]]

        for i_cur in sample_currents_a:
            td_i = _iec60255_operating_time_s(r_dn, i_cur)
            tu_i = _iec60255_operating_time_s(r_up, i_cur)
            mg_i = (tu_i - td_i) if (math.isfinite(td_i) and math.isfinite(tu_i)) else -float("inf")
            if mg_i < worst_margin_s:
                worst_margin_s = mg_i
                worst_i_a = i_cur
            m_u_i = i_cur / r_up["pickup_current_a"]
            if math.isfinite(td_i) and m_u_i > 1.0 + 1e-6:
                denom_u = (m_u_i ** r_up["alpha_exponent"]) - 1.0
                if denom_u > 1e-12:
                    req_tms_candidates.append(((td_i + cti_s) * denom_u) / r_up["k_constant"])

        rec_tms_up = round(math.ceil(max(req_tms_candidates) * 1000.0 - 1e-9) / 1000.0, 3)
        inst_overlap = (
            r_up["instantaneous_pickup_a"] is not None
            and float(r_up["instantaneous_pickup_a"]) <= ik_max_a + 1e-6
            and (margin_max_s < cti_s - 1e-6)
        )
        ok_max = math.isfinite(margin_max_s) and margin_max_s >= cti_s - 1e-6
        ok_min = math.isfinite(margin_min_s) and margin_min_s >= cti_s - 1e-6
        ok_curve = math.isfinite(worst_margin_s) and worst_margin_s >= cti_s - 1e-6
        pair_ok = bool(pickup_sensitive and ok_max and ok_min and ok_curve and not inst_overlap)

        if not pair_ok:
            overall_coordinated = False
            reasons_zh: list[str] = []
            if not pickup_sensitive:
                reasons_zh.append(
                    f"最小短路电流 {ik_min_a / 1000.0:.3f}kA 下启动灵敏度不足 (M_down={m_dn_min:.2f}, M_up={m_up_min:.2f} <= 1.05)"
                )
            if inst_overlap:
                reasons_zh.append(
                    f"上级速断定值 ({float(r_up['instantaneous_pickup_a']) / 1000.0:.2f}kA) 未躲过下级最大短路电流 ({ik_max_a / 1000.0:.2f}kA)"
                )
            if math.isfinite(worst_margin_s) and worst_margin_s < cti_s - 1e-6:
                reasons_zh.append(
                    f"在 I={worst_i_a / 1000.0:.3f}kA 处动作级差 Δt={worst_margin_s:.3f}s < CTI={cti_s:.2f}s"
                )
            recommendations.append(
                {
                    "upstream_relay_id": r_up["id"],
                    "downstream_relay_id": r_dn["id"],
                    "current_upstream_tms": round(r_up["tms"], 4),
                    "recommended_upstream_tms": rec_tms_up,
                    "recommended_instantaneous_pickup_a": (
                        round(1.25 * ik_max_a, 1) if inst_overlap else r_up["instantaneous_pickup_a"]
                    ),
                    "recommended_max_pickup_a": round(ik_min_a / 1.30, 1) if m_up_min <= 1.05 else round(r_up["pickup_current_a"], 1),
                    "suggestion_zh": (
                        f"建议将上级保护 {r_up['name']} ({r_up['curve']}) 时间常数 TMS 由 {r_up['tms']:.3f} 上调至 >= {rec_tms_up:.3f}"
                        + (f"，并将速断定值提高至 >= {1.25 * ik_max_a / 1000.0:.2f}kA" if inst_overlap else "")
                        + (f"，同时下调启动电流至 <= {ik_min_a / 1300.0:.3f}kA 以满足最小故障灵敏度" if m_up_min <= 1.05 else "")
                        + f"（原因：{'；'.join(reasons_zh)}）。"
                    ),
                }
            )
        else:
            recommendations.append(
                {
                    "upstream_relay_id": r_up["id"],
                    "downstream_relay_id": r_dn["id"],
                    "current_upstream_tms": round(r_up["tms"], 4),
                    "recommended_upstream_tms": round(r_up["tms"], 4),
                    "suggestion_zh": (
                        f"上下级保护 {r_dn['name']} -> {r_up['name']} 在全故障区间 [{ik_min_a / 1000.0:.2f}, {ik_max_a / 1000.0:.2f}]kA "
                        f"内最小动作级差 Δt_min={worst_margin_s:.3f}s >= CTI={cti_s:.2f}s，选择性配合合格。"
                    ),
                }
            )

        if math.isfinite(worst_margin_s):
            global_min_margin_s = min(global_min_margin_s, worst_margin_s)
        else:
            global_min_margin_s = -float("inf")

        pair_evaluations.append(
            {
                "downstream_id": r_dn["id"],
                "upstream_id": r_up["id"],
                "downstream_curve": r_dn["curve"],
                "upstream_curve": r_up["curve"],
                "cti_s": round(cti_s, 4),
                "max_fault": {
                    "current_ka": round(ik_max_a / 1000.0, 4),
                    "t_downstream_s": round(t_dn_max, 4) if math.isfinite(t_dn_max) else None,
                    "t_upstream_s": round(t_up_max, 4) if math.isfinite(t_up_max) else None,
                    "margin_s": round(margin_max_s, 4) if math.isfinite(margin_max_s) else None,
                    "selective": ok_max,
                },
                "min_fault": {
                    "current_ka": round(ik_min_a / 1000.0, 4),
                    "t_downstream_s": round(t_dn_min, 4) if math.isfinite(t_dn_min) else None,
                    "t_upstream_s": round(t_up_min, 4) if math.isfinite(t_up_min) else None,
                    "margin_s": round(margin_min_s, 4) if math.isfinite(margin_min_s) else None,
                    "selective": ok_min,
                },
                "worst_case_current_ka": round(worst_i_a / 1000.0, 4),
                "min_margin_s": round(worst_margin_s, 4) if math.isfinite(worst_margin_s) else None,
                "pickup_sensitivity_ok": pickup_sensitive,
                "recommended_upstream_tms": rec_tms_up,
                "coordinated": pair_ok,
            }
        )

    tcc_curves = [
        {
            "id": r["id"],
            "name": r["name"],
            "curve": r["curve"],
            "tms": round(r["tms"], 4),
            "pickup_current_a": round(r["pickup_current_a"], 2),
            "points": [
                {
                    "current_ka": round(ic / 1000.0, 4),
                    "time_s": round(t_val, 4) if math.isfinite(t_val := _iec60255_operating_time_s(r, ic)) else None,
                }
                for ic in sample_currents_a
            ],
        }
        for r in relays
    ]

    return {
        "standard": "IEC 60255-151",
        "status": "passed" if overall_coordinated else "failed",
        "coordinated": overall_coordinated,
        "cti_s": round(cti_s, 4),
        "max_fault_current_ka": round(ik_max_a / 1000.0, 4),
        "min_fault_current_ka": round(ik_min_a / 1000.0, 4),
        "min_margin_s": round(global_min_margin_s, 4) if math.isfinite(global_min_margin_s) else None,
        "coupled_iec60909": sc_coupled,
        "relays": [
            {
                "id": r["id"],
                "name": r["name"],
                "curve": r["curve"],
                "k_constant": r["k_constant"],
                "alpha_exponent": r["alpha_exponent"],
                "tms": round(r["tms"], 4),
                "pickup_current_a": round(r["pickup_current_a"], 2),
                "instantaneous_pickup_a": r["instantaneous_pickup_a"],
                "instantaneous_delay_s": round(float(r["instantaneous_delay_s"]), 4),
            }
            for r in relays
        ],
        "pair_evaluations": pair_evaluations,
        "recommendations": recommendations,
        "tcc_curves": tcc_curves,
    }


_GB_BREAKER_ICU_KA: tuple[float, ...] = (16.0, 20.0, 25.0, 31.5, 40.0, 50.0, 63.0, 80.0, 100.0)
_GB_BREAKER_IN_A: tuple[int, ...] = (630, 1250, 1600, 2000, 2500, 3150, 4000, 5000, 6300)
_GB_CT_PRIMARIES_A: tuple[int, ...] = (
    50, 75, 100, 150, 200, 300, 400, 600, 800, 1000, 1200, 1500, 2000, 2500, 3000, 4000, 5000, 6000, 8000
)

# (designation, cross_section_mm2, continuous_ampacity_a, thermal_coeff_c, dynamic_ip_limit_ka)
_HV_OUTDOOR_CONDUCTORS: tuple[tuple[str, float, float, float, float], ...] = (
    ("LGJ-240/30", 240.0, 610.0, 90.0, 115.0),
    ("LGJ-300/40", 300.0, 710.0, 90.0, 130.0),
    ("LGJ-400/50", 400.0, 845.0, 90.0, 150.0),
    ("LGJT-630", 630.0, 1180.0, 90.0, 180.0),
    ("2xLGJ-400/50", 800.0, 1580.0, 90.0, 210.0),
    ("LDRE-120/110", 1250.0, 2650.0, 95.0, 250.0),
    ("LDRE-150/136", 1850.0, 3600.0, 95.0, 300.0),
)
_MV_LV_CU_BUSBARS: tuple[tuple[str, float, float, float, float], ...] = (
    ("TMY-40x4", 160.0, 700.0, 171.0, 65.0),
    ("TMY-50x5", 250.0, 960.0, 171.0, 85.0),
    ("TMY-63x6.3", 397.0, 1350.0, 171.0, 110.0),
    ("TMY-80x8", 640.0, 1900.0, 171.0, 140.0),
    ("TMY-100x10", 1000.0, 2580.0, 171.0, 175.0),
    ("2xTMY-100x10", 2000.0, 4620.0, 171.0, 225.0),
    ("3xTMY-125x10", 3750.0, 6800.0, 171.0, 280.0),
)
_MV_LV_AL_BUSBARS: tuple[tuple[str, float, float, float, float], ...] = (
    ("LMY-50x5", 250.0, 740.0, 90.0, 55.0),
    ("LMY-63x6.3", 397.0, 1040.0, 90.0, 75.0),
    ("LMY-80x8", 640.0, 1460.0, 90.0, 105.0),
    ("LMY-100x10", 1000.0, 1980.0, 90.0, 135.0),
    ("2xLMY-100x10", 2000.0, 3550.0, 90.0, 185.0),
    ("2xLMY-125x10", 2500.0, 4350.0, 90.0, 220.0),
)


def _select_gb_breaker(
    voltage_kv: float,
    i_load_a: float,
    ik_max_ka: float,
    ip_max_ka: float,
    i2t_max_ka2s: float,
) -> dict[str, Any]:
    t_cw = 1.0 if voltage_kv <= 1.0 else 4.0
    peak_factor = 2.2 if voltage_kv <= 1.0 else 2.5
    req_in = max(400.0, (1.05 if voltage_kv <= 1.0 else 1.25) * i_load_a)
    in_sel = next((v for v in _GB_BREAKER_IN_A if v >= req_in - 1e-6), _GB_BREAKER_IN_A[-1])

    icu_sel = _GB_BREAKER_ICU_KA[-1]
    for cand_icu in _GB_BREAKER_ICU_KA:
        peak_cap = peak_factor * cand_icu
        i2t_cap = (cand_icu**2) * t_cw
        if cand_icu >= ik_max_ka * 1.02 and peak_cap >= ip_max_ka - 1e-6 and i2t_cap >= i2t_max_ka2s - 1e-6:
            icu_sel = cand_icu
            break

    icw_sel = icu_sel
    rated_peak = round(peak_factor * icu_sel, 2)
    continuous_ok = bool(in_sel >= i_load_a - 1e-6 and in_sel >= req_in - 1e-6)
    breaking_and_dynamic_ok = bool(
        icu_sel >= ik_max_ka - 1e-6
        and rated_peak >= ip_max_ka - 1e-6
        and (icw_sel**2) * t_cw >= i2t_max_ka2s - 1e-6
    )
    if voltage_kv >= 220.0:
        model = f"LW10B-252/{in_sel}-{icu_sel:g}"
    elif voltage_kv >= 110.0:
        model = f"LW36-126/{in_sel}-{icu_sel:g}"
    elif voltage_kv >= 35.0:
        model = f"ZN85-40.5/{in_sel}-{icu_sel:g}"
    elif voltage_kv > 1.0:
        model = f"ZN63A-12/{in_sel}-{icu_sel:g}"
    else:
        model = f"DW45-{in_sel}/{icu_sel:g}kA"

    return {
        "model": model,
        "rated_current_a": in_sel,
        "demand_current_a": round(req_in, 1),
        "continuous_ok": continuous_ok,
        "breaking_and_dynamic_ok": breaking_and_dynamic_ok,
        "rated_breaking_ka": icu_sel,
        "icu_ka": icu_sel,
        "icw_ka": icw_sel,
        "rated_thermal_ka": icw_sel,
        "thermal_time_s": t_cw,
        "rated_peak_ka": rated_peak,
        "peak_factor": peak_factor,
    }


def _select_gb_ct(
    voltage_kv: float,
    i_load_a: float,
    ik_max_ka: float,
    ik_min_ka: float,
    ith_max_ka: float,
    t_clear_s: float,
) -> dict[str, Any]:
    sec_a = 1 if voltage_kv >= 220.0 else 5
    # Short-time thermal current factor K_th ~ 100 for 1s (`I_th_ct_1s = 100 * I_p1 >= Ith * sqrt(t_k)`)
    req_thermal_p1 = (ith_max_ka * 1000.0 * math.sqrt(max(t_clear_s, 0.2))) / 100.0
    req_p1 = max(50.0, 1.20 * i_load_a, req_thermal_p1)
    p1_sel = next((p for p in _GB_CT_PRIMARIES_A if p >= req_p1 - 1e-6), _GB_CT_PRIMARIES_A[-1])
    alf_ratio = (ik_max_ka * 1000.0) / float(p1_sel)
    prot_class = "5P30" if alf_ratio > 20.0 else "5P20"
    acc_class = f"0.2S/{prot_class}"
    min_fault_mult = (ik_min_ka * 1000.0) / float(p1_sel)
    return {
        "ratio": f"{p1_sel}/{sec_a}A",
        "primary_a": p1_sel,
        "secondary_a": sec_a,
        "accuracy_class": acc_class,
        "max_fault_multiple": round(alf_ratio, 2),
        "min_fault_sensitivity_multiple": round(min_fault_mult, 2),
        "sensitivity_ok": bool(min_fault_mult >= 1.2),
    }


def _select_dl5222_busbar(
    voltage_kv: float,
    i_load_a: float,
    ith_max_ka: float,
    ip_max_ka: float,
    t_clear_s: float,
    *,
    material: str = "Cu",
) -> dict[str, Any]:
    if voltage_kv >= 110.0:
        catalog = _HV_OUTDOOR_CONDUCTORS
        c_th_default = 90.0
    elif material.strip().lower().startswith("al"):
        catalog = _MV_LV_AL_BUSBARS
        c_th_default = 90.0
    else:
        catalog = _MV_LV_CU_BUSBARS
        c_th_default = 171.0

    s_min_mm2 = (ith_max_ka * 1000.0 * math.sqrt(max(t_clear_s, 0.05))) / c_th_default
    req_amp = 1.25 * i_load_a
    chosen = catalog[-1]
    for row in catalog:
        desig, area_mm2, amp_a, c_th, ip_lim_ka = row
        s_req_row = (ith_max_ka * 1000.0 * math.sqrt(max(t_clear_s, 0.05))) / c_th
        if area_mm2 >= s_req_row - 1e-6 and amp_a >= req_amp - 1e-6 and ip_lim_ka >= ip_max_ka - 1e-6:
            chosen = row
            s_min_mm2 = s_req_row
            break

    return {
        "designation": chosen[0],
        "cross_section_mm2": chosen[1],
        "min_thermal_section_mm2": round(s_min_mm2, 2),
        "rated_ampacity_a": chosen[2],
        "demand_ampacity_a": round(req_amp, 1),
        "dynamic_ip_limit_ka": chosen[4],
        "demand_ip_ka": round(ip_max_ka, 3),
        "thermal_and_dynamic_ok": bool(
            chosen[1] >= s_min_mm2 - 1e-6 and chosen[2] >= req_amp - 1e-6 and chosen[4] >= ip_max_ka - 1e-6
        ),
    }


def auto_size_switchgear_from_fault(fault_spec: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Run dual-mode (`max`/`min`) IEC 60909 fault analysis and auto-size GB/T breakers, CTs, and busbars."""
    base_cfg = {k: v for k, v in dict(fault_spec or {}).items() if k != "fault_mode"}
    sc_max = compute_short_circuit_and_breaker_check(base_cfg, fault_mode="max")
    sc_min = compute_short_circuit_and_breaker_check(base_cfg, fault_mode="min")

    k1_max = sc_max["hv_fault_k1"]
    k1_min = sc_min["hv_fault_k1"]
    k2_max = sc_max["lv_fault_k2"]
    k2_min = sc_min["lv_fault_k2"]

    u_hv = float(k1_max["voltage_kv"])
    u_lv = float(k2_max["voltage_kv"])
    s_tr = float(base_cfg.get("transformer_mva", 50.0))
    n_par = int(k2_max["parallel_transformers"])
    t_clear = float(sc_max["fault_clearing_time_s"])
    bus_mat = str(base_cfg.get("busbar_material", "Cu"))

    i_load_hv_a = (n_par * s_tr * 1000.0) / (math.sqrt(3.0) * u_hv)
    i_load_lv_a = (s_tr * 1000.0) / (math.sqrt(3.0) * u_lv)

    hv_brk = _select_gb_breaker(
        u_hv,
        i_load_hv_a,
        float(k1_max["ik_initial_ka"]),
        float(k1_max["ip_peak_ka"]),
        float(k1_max["thermal_i2t_ka2s"]),
    )
    lv_brk = _select_gb_breaker(
        u_lv,
        i_load_lv_a,
        float(k2_max["ik_initial_ka"]),
        float(k2_max["ip_peak_ka"]),
        float(k2_max["thermal_i2t_ka2s"]),
    )
    hv_ct = _select_gb_ct(
        u_hv,
        i_load_hv_a,
        float(k1_max["ik_initial_ka"]),
        float(k1_min["ik_initial_ka"]),
        float(k1_max["ith_thermal_ka"]),
        t_clear,
    )
    lv_ct = _select_gb_ct(
        u_lv,
        i_load_lv_a,
        float(k2_max["ik_initial_ka"]),
        float(k2_min["ik_initial_ka"]),
        float(k2_max["ith_thermal_ka"]),
        t_clear,
    )
    hv_bus = _select_dl5222_busbar(
        u_hv,
        i_load_hv_a,
        float(k1_max["ith_thermal_ka"]),
        float(k1_max["ip_peak_ka"]),
        t_clear,
        material=bus_mat,
    )
    lv_bus = _select_dl5222_busbar(
        u_lv,
        i_load_lv_a,
        float(k2_max["ith_thermal_ka"]),
        float(k2_max["ip_peak_ka"]),
        t_clear,
        material=bus_mat,
    )

    verified_sc = compute_short_circuit_and_breaker_check(
        {**base_cfg, "hv_breaker": hv_brk, "lv_breaker": lv_brk},
        fault_mode="max",
    )

    failure_reasons: list[str] = []
    if verified_sc["status"] != "passed":
        failure_reasons.append("short_circuit_breaker_stability_failed")
    if not hv_brk["continuous_ok"] or not hv_brk["breaking_and_dynamic_ok"]:
        failure_reasons.append("hv_breaker_rating_insufficient")
    if not lv_brk["continuous_ok"] or not lv_brk["breaking_and_dynamic_ok"]:
        failure_reasons.append("lv_breaker_rating_insufficient")
    if not hv_bus["thermal_and_dynamic_ok"]:
        failure_reasons.append("hv_busbar_thermal_or_dynamic_failed")
    if not lv_bus["thermal_and_dynamic_ok"]:
        failure_reasons.append("lv_busbar_thermal_or_dynamic_failed")
    if not hv_ct["sensitivity_ok"]:
        failure_reasons.append("hv_ct_min_fault_sensitivity_failed")
    if not lv_ct["sensitivity_ok"]:
        failure_reasons.append("lv_ct_min_fault_sensitivity_failed")
    overall_status = "passed" if not failure_reasons else "failed"

    k1_lines = [
        f"K1({u_hv:g}kV) Ik''={k1_max['ik_initial_ka']:.2f}/{k1_min['ik_initial_ka']:.2f}kA(max/min) ip={k1_max['ip_peak_ka']:.2f}kA",
        f"QF:{hv_brk['model']}(Icu={hv_brk['icu_ka']:g}kA/Icw={hv_brk['icw_ka']:g}kA) CT:{hv_ct['ratio']}({hv_ct['accuracy_class']}) 母线:{hv_bus['designation']}",
    ]
    k2_lines = [
        f"K2({u_lv:g}kV) Ik''={k2_max['ik_initial_ka']:.2f}/{k2_min['ik_initial_ka']:.2f}kA(max/min) ip={k2_max['ip_peak_ka']:.2f}kA",
        f"QF:{lv_brk['model']}(Icu={lv_brk['icu_ka']:g}kA/Icw={lv_brk['icw_ka']:g}kA) CT:{lv_ct['ratio']}({lv_ct['accuracy_class']}) 母线:{lv_bus['designation']}",
    ]

    return {
        "schema_version": "cad-fault-autosizing/v1",
        "standard": "IEC 60909 / DL/T 5222 / GB/T 1984",
        "status": overall_status,
        "passed": overall_status == "passed",
        "failure_reasons": failure_reasons,
        "max_fault": verified_sc,
        "min_fault": sc_min,
        "k1_max_ik_ka": k1_max["ik_initial_ka"],
        "k1_min_ik_ka": k1_min["ik_initial_ka"],
        "k2_max_ik_ka": k2_max["ik_initial_ka"],
        "k2_min_ik_ka": k2_min["ik_initial_ka"],
        "hv_breaker": hv_brk,
        "lv_breaker": lv_brk,
        "hv_ct": hv_ct,
        "lv_ct": lv_ct,
        "hv_busbar": hv_bus,
        "lv_busbar": lv_bus,
        "k1_hv": {
            "point": "K1",
            "voltage_kv": u_hv,
            "load_current_a": round(i_load_hv_a, 2),
            "ik_max_ka": k1_max["ik_initial_ka"],
            "ik_min_ka": k1_min["ik_initial_ka"],
            "ip_max_ka": k1_max["ip_peak_ka"],
            "ith_max_ka": k1_max["ith_thermal_ka"],
            "breaker": hv_brk,
            "ct": hv_ct,
            "busbar": hv_bus,
            "badge_lines": k1_lines,
        },
        "k2_lv": {
            "point": "K2",
            "voltage_kv": u_lv,
            "load_current_a": round(i_load_lv_a, 2),
            "ik_max_ka": k2_max["ik_initial_ka"],
            "ik_min_ka": k2_min["ik_initial_ka"],
            "ip_max_ka": k2_max["ip_peak_ka"],
            "ith_max_ka": k2_max["ith_thermal_ka"],
            "breaker": lv_brk,
            "ct": lv_ct,
            "busbar": lv_bus,
            "badge_lines": k2_lines,
        },
    }


def export_tcc_coordination_plot(
    tcc_result_or_spec: Mapping[str, Any],
    *,
    output_dxf_path: Path | str | None = None,
    output_svg_path: Path | str | None = None,
) -> dict[str, Any]:
    """Plot IEC 60255 Time-Current Coordination (TCC) curves in log-log coordinates (`I` [A] vs `t` [s])
    with `Ik_min` / `Ik_max` fault markers and `CTI >= 0.30s` double-arrow annotations to vector DXF & SVG.
    """
    from xml.sax.saxutils import escape
    import os
    import tempfile

    if not isinstance(tcc_result_or_spec, Mapping):
        raise ValueError(f"tcc_result_or_spec must be a mapping, got {type(tcc_result_or_spec).__name__}")

    if (
        "pair_evaluations" in tcc_result_or_spec
        and "relays" in tcc_result_or_spec
        and "max_fault_current_ka" in tcc_result_or_spec
    ):
        tcc_res = dict(tcc_result_or_spec)
    else:
        tcc_res = evaluate_iec60255_relay_coordination(tcc_result_or_spec)

    relays = list(tcc_res["relays"])
    pairs = list(tcc_res["pair_evaluations"])
    cti_s = float(tcc_res["cti_s"])
    ik_max_a = float(tcc_res["max_fault_current_ka"]) * 1000.0
    ik_min_a = float(tcc_res["min_fault_current_ka"]) * 1000.0

    min_pickup_a = min(float(r["pickup_current_a"]) for r in relays)
    d_i_min = math.floor(math.log10(max(10.0, min_pickup_a * 0.55)))
    d_i_max = math.ceil(math.log10(max(ik_max_a * 1.8, min_pickup_a * 20.0)))
    if d_i_max <= d_i_min + 1:
        d_i_max = d_i_min + 2
    i_min_plot = 10.0**d_i_min
    i_max_plot = 10.0**d_i_max

    d_t_min, d_t_max = -2, 2  # [0.01 s .. 100.0 s]
    t_min_plot, t_max_plot = 10.0**d_t_min, 10.0**d_t_max

    W, H = 420.0, 297.0
    px0, py0, px1, py1 = 52.0, 42.0, 240.0, 256.0
    pw, ph = px1 - px0, py1 - py0

    def map_x(curr_a: float) -> float:
        clamped = max(i_min_plot, min(i_max_plot, curr_a))
        return px0 + pw * (math.log10(clamped) - d_i_min) / float(d_i_max - d_i_min)

    def map_y(time_s: float) -> float:
        clamped = max(t_min_plot, min(t_max_plot, time_s))
        return py0 + ph * (math.log10(clamped) - d_t_min) / float(d_t_max - d_t_min)

    doc = ezdxf.new("R2018")
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    doc.header["$EXTMIN"] = (0.0, 0.0, 0.0)
    doc.header["$EXTMAX"] = (W, H, 0.0)

    for lname, col, lw in (
        ("FRAME", 7, 50),
        ("TITLE", 7, 35),
        ("TCC_AXIS", 7, 30),
        ("TCC_GRID", 8, 13),
        ("TCC_CURVE", 3, 35),
        ("TCC_FAULT", 1, 25),
        ("TCC_CTI", 6, 25),
        ("SCHEDULE", 7, 18),
        ("TEXT", 7, 18),
    ):
        if lname not in doc.layers:
            doc.layers.add(lname, color=col, lineweight=lw)

    if "TCC_ZH" not in doc.styles:
        doc.styles.add("TCC_ZH", font="SimSun.ttf")

    msp = doc.modelspace()
    svg_elems: list[str] = []

    def sy(y_val: float) -> float:
        return H - y_val

    def add_line(x1: float, y1: float, x2: float, y2: float, layer: str, *, stroke: str = "#222", sw: float = 0.25, dash: str = "") -> None:
        msp.add_line((x1, y1), (x2, y2), dxfattribs={"layer": layer})
        da = f' stroke-dasharray="{dash}"' if dash else ""
        svg_elems.append(
            f'<line x1="{x1:.3f}" y1="{sy(y1):.3f}" x2="{x2:.3f}" y2="{sy(y2):.3f}" stroke="{stroke}" stroke-width="{sw}"{da} fill="none"/>'
        )

    def add_poly(pts: Sequence[tuple[float, float]], layer: str, *, close: bool = False, color: int | None = None, stroke: str = "#222", sw: float = 0.35, dash: str = "") -> None:
        attribs: dict[str, Any] = {"layer": layer}
        if color is not None:
            attribs["color"] = color
        msp.add_lwpolyline(list(pts), close=close, dxfattribs=attribs)
        pts_svg = list(pts) + ([pts[0]] if close and pts else [])
        p_str = " ".join(f"{p[0]:.3f},{sy(p[1]):.3f}" for p in pts_svg)
        da = f' stroke-dasharray="{dash}"' if dash else ""
        svg_elems.append(f'<polyline points="{p_str}" stroke="{stroke}" stroke-width="{sw}"{da} fill="none"/>')

    def add_text(
        txt: str,
        x: float,
        y: float,
        size: float,
        layer: str = "TEXT",
        *,
        align: str = "left",
        rotate: float = 0.0,
        fill: str = "#111",
        color: int | None = None,
        is_titleblock: bool = False,
    ) -> None:
        attribs: dict[str, Any] = {"layer": layer, "style": "TCC_ZH", "height": size, "rotation": rotate}
        if color is not None:
            attribs["color"] = color
        t_ent = msp.add_text(str(txt), dxfattribs=attribs)
        if align == "center":
            t_ent.set_placement((x, y), align=ezdxf.enums.TextEntityAlignment.BOTTOM_CENTER)
        elif align == "right":
            t_ent.set_placement((x, y), align=ezdxf.enums.TextEntityAlignment.BOTTOM_RIGHT)
        else:
            t_ent.set_placement((x, y))
        if is_titleblock:
            if "CAD_TITLEBLOCK" not in doc.appids:
                doc.appids.add("CAD_TITLEBLOCK")
            t_ent.set_xdata("CAD_TITLEBLOCK", [(1000, "TITLEBLOCK_FIELD")])
        anchor = {"left": "start", "center": "middle", "right": "end"}.get(align, "start")
        yv = sy(y + 0.35 * size)
        tr = f' transform="rotate({-rotate:.2f} {x:.3f} {yv:.3f})"' if abs(rotate) > 1e-3 else ""
        svg_elems.append(
            f'<text x="{x:.3f}" y="{yv:.3f}" font-size="{size:.2f}" fill="{fill}" text-anchor="{anchor}" '
            f'font-family="SimSun, Noto Sans CJK SC, sans-serif"{tr}>{escape(str(txt))}</text>'
        )

    # 1. Sheet frame & title block
    add_poly([(0, 0), (W, 0), (W, H), (0, H)], "FRAME", close=True, stroke="#111", sw=0.35)
    add_poly([(25, 10), (W - 10, 10), (W - 10, H - 10), (25, H - 10)], "FRAME", close=True, stroke="#111", sw=0.60)
    add_text("IEC 60255 继电保护反时限配合特性图 (TCC Log-Log)", 52.0, 274.0, 4.5, "TITLE")

    # 2. Log-Log Grid & Axes
    add_poly([(px0, py0), (px1, py0), (px1, py1), (px0, py1)], "TCC_AXIS", close=True, stroke="#111", sw=0.50)
    for dec_i in range(d_i_min, d_i_max + 1):
        base_i = 10.0**dec_i
        xm = map_x(base_i)
        if dec_i not in (d_i_min, d_i_max):
            add_line(xm, py0, xm, py1, "TCC_GRID", stroke="#bbb", sw=0.22)
        lbl_i = f"{base_i / 1000.0:g}kA" if base_i >= 1000.0 else f"{base_i:g}A"
        add_text(lbl_i, xm, py0 - 5.2, 2.2, align="center")
        if dec_i < d_i_max:
            for mult in range(2, 10):
                xs_sub = map_x(base_i * mult)
                add_line(xs_sub, py0, xs_sub, py1, "TCC_GRID", stroke="#e2e5ea", sw=0.12)

    for dec_t in range(d_t_min, d_t_max + 1):
        base_t = 10.0**dec_t
        ym = map_y(base_t)
        if dec_t not in (d_t_min, d_t_max):
            add_line(px0, ym, px1, ym, "TCC_GRID", stroke="#bbb", sw=0.22)
        add_text(f"{base_t:g}s", px0 - 2.2, ym - 1.0, 2.2, align="right")
        if dec_t < d_t_max:
            for mult in range(2, 10):
                ys_sub = map_y(base_t * mult)
                add_line(px0, ys_sub, px1, ys_sub, "TCC_GRID", stroke="#e2e5ea", sw=0.12)

    add_text("一次短路/负荷电流 I [A] (对数坐标)", 0.5 * (px0 + px1), py0 - 12.5, 2.7, align="center")
    add_text("保护动作时间 t [s] (对数坐标)", px0 - 16.5, 0.5 * (py0 + py1), 2.7, align="center", rotate=90.0)

    # 3. Relay Inverse-Time + Instantaneous Curves
    palette = ((3, "#0d9488"), (5, "#2563eb"), (30, "#d97706"), (6, "#9333ea"))
    plotted_curves: list[dict[str, Any]] = []
    n_pts = 96

    for r_idx, r in enumerate(relays):
        aci_col, hex_col = palette[r_idx % len(palette)]
        ip_a = float(r["pickup_current_a"])
        inst_a = r.get("instantaneous_pickup_a")
        inst_delay = float(r.get("instantaneous_delay_s", r.get("instantaneous_time_s", 0.04)))
        i_start = max(i_min_plot, ip_a * 1.03)
        i_idmt_end = min(i_max_plot, float(inst_a) if inst_a is not None else i_max_plot * 0.92)

        curve_pts: list[tuple[float, float]] = []
        if i_idmt_end > i_start * 1.005:
            l0, l1 = math.log(i_start), math.log(i_idmt_end)
            for k in range(n_pts):
                ic = math.exp(l0 + (l1 - l0) * (k / float(n_pts - 1)))
                m_r = ic / ip_a
                denom = (m_r ** float(r["alpha_exponent"])) - 1.0
                if denom <= 1e-12:
                    continue
                t_v = float(r["tms"]) * float(r["k_constant"]) / denom
                if t_min_plot <= t_v <= t_max_plot:
                    curve_pts.append((round(map_x(ic), 3), round(map_y(t_v), 3)))

        if inst_a is not None and float(inst_a) <= i_max_plot:
            xi_inst = round(map_x(float(inst_a)), 3)
            yi_inst = round(map_y(max(t_min_plot, inst_delay)), 3)
            curve_pts.append((xi_inst, yi_inst))
            xi_end = round(map_x(min(i_max_plot, max(float(inst_a) * 1.6, ik_max_a * 1.15))), 3)
            if xi_end > xi_inst + 0.2:
                curve_pts.append((xi_end, yi_inst))

        if len(curve_pts) >= 2:
            add_poly(curve_pts, "TCC_CURVE", color=aci_col, stroke=hex_col, sw=0.55)

        # Pickup vertical reference tick
        if i_min_plot <= ip_a <= i_max_plot:
            x_ip = map_x(ip_a)
            add_line(x_ip, py0, x_ip, py0 + 8.0, "TCC_CURVE", stroke=hex_col, sw=0.22, dash="2,1.5")

        plotted_curves.append(
            {
                "relay_id": r["id"],
                "name": r["name"],
                "curve": r["curve"],
                "tms": r["tms"],
                "pickup_current_a": ip_a,
                "instantaneous_pickup_a": inst_a,
                "instantaneous_delay_s": round(inst_delay, 4),
                "vertex_count": len(curve_pts),
            }
        )

    # 4. Vertical Fault Current Markers (`Ik,min` and `Ik,max`)
    x_ik_min = map_x(ik_min_a)
    x_ik_max = map_x(ik_max_a)
    add_line(x_ik_min, py0, x_ik_min, py1, "TCC_FAULT", stroke="#dc2626", sw=0.35, dash="3.2,1.8")
    add_line(x_ik_max, py0, x_ik_max, py1, "TCC_FAULT", stroke="#b91c1c", sw=0.40, dash="4.0,1.8")

    # Stagger top labels so close Ik,min / Ik,max markers never overlap
    add_text(f"Ik,min={ik_min_a / 1000.0:.2f}kA", x_ik_min - 1.5, py1 + 2.2, 2.2, "TCC_FAULT", align="right", fill="#dc2626")
    add_text(f"Ik,max={ik_max_a / 1000.0:.2f}kA", x_ik_max + 1.5, py1 + 6.4, 2.2, "TCC_FAULT", align="left", fill="#b91c1c")

    # 5. Annotated CTI Margin Double-Headed Arrows (`CTI >= 0.30s`) & Unselective Crossover Red Warnings
    relay_by_id = {str(r["id"]): r for r in relays}
    cti_annotations: list[dict[str, Any]] = []
    for p_idx, pe in enumerate(pairs):
        mf = pe["max_fault"]
        ann_curr_ka = float(mf["current_ka"])
        tdn = mf.get("t_downstream_s")
        tup = mf.get("t_upstream_s")
        margin_s = mf.get("margin_s")

        # If max_fault looks selective (or infinite) while worst_case_current_ka has a worse/negative margin, annotate worst point
        wc_ka = pe.get("worst_case_current_ka")
        min_mg = pe.get("min_margin_s")
        r_dn_obj = relay_by_id.get(str(pe["downstream_id"]))
        r_up_obj = relay_by_id.get(str(pe["upstream_id"]))
        if (
            not pe.get("coordinated", True)
            and wc_ka is not None
            and min_mg is not None
            and r_dn_obj is not None
            and r_up_obj is not None
            and (margin_s is None or float(min_mg) < float(margin_s) - 1e-4)
        ):
            wc_a = float(wc_ka) * 1000.0
            td_wc = _iec60255_operating_time_s(r_dn_obj, wc_a)
            tu_wc = _iec60255_operating_time_s(r_up_obj, wc_a)
            if math.isfinite(td_wc) and math.isfinite(tu_wc):
                ann_curr_ka = float(wc_ka)
                tdn = round(td_wc, 4)
                tup = round(tu_wc, 4)
                margin_s = round(tu_wc - td_wc, 4)

        if tdn is None or tup is None or margin_s is None:
            continue

        x_ref = map_x(ann_curr_ka * 1000.0)
        x_arr = min(px1 - 4.0, max(px0 + 6.0, x_ref - 4.0 * p_idx))
        is_selective = bool(pe.get("coordinated", False) and margin_s >= cti_s - 1e-6 and tup > tdn)
        is_crossover = bool(tup <= tdn)

        if is_selective:
            y_lo = map_y(tdn)
            y_hi = map_y(tup)
            add_line(x_arr, y_lo, x_arr, y_hi, "TCC_CTI", stroke="#9333ea", sw=0.42)
            add_line(x_arr - 2.2, y_lo, x_ref, y_lo, "TCC_CTI", stroke="#9333ea", sw=0.22)
            add_line(x_arr - 2.2, y_hi, x_ref, y_hi, "TCC_CTI", stroke="#9333ea", sw=0.22)
            if y_hi - y_lo >= 4.2:
                ah, aw = min(2.2, 0.30 * (y_hi - y_lo)), 0.85
                add_poly([(x_arr, y_lo), (x_arr - aw, y_lo + ah), (x_arr + aw, y_lo + ah)], "TCC_CTI", close=True, color=6, stroke="#9333ea", sw=0.28)
                add_poly([(x_arr, y_hi), (x_arr - aw, y_hi - ah), (x_arr + aw, y_hi - ah)], "TCC_CTI", close=True, color=6, stroke="#9333ea", sw=0.28)
            lbl_cti = f"Δt={margin_s:.2f}s (CTI>={cti_s:.2f}s)"
            y_mid_cti = min(py1 - 4.0, max(py0 + 3.0, 0.5 * (y_lo + y_hi) - 1.0 + 4.8 * p_idx))
            add_text(lbl_cti, max(px0 + 2.0, x_arr - 2.6), y_mid_cti, 2.1, "TCC_CTI", align="right", fill="#7e22ce")
            warn_msg: str | None = None
        else:
            y_dn_p = map_y(tdn)
            y_up_p = map_y(tup)
            y_lo = min(y_dn_p, y_up_p)
            y_hi = max(y_dn_p, y_up_p)
            add_line(x_arr, y_lo, x_arr, y_hi, "TCC_FAULT", stroke="#dc2626", sw=0.52)
            add_line(x_arr - 2.4, y_dn_p, x_ref, y_dn_p, "TCC_FAULT", stroke="#dc2626", sw=0.26)
            add_line(x_arr - 2.4, y_up_p, x_ref, y_up_p, "TCC_FAULT", stroke="#dc2626", sw=0.26)
            ym_warn = 0.5 * (y_lo + y_hi)
            # Red X / diamond warning marker at crossover or insufficient-CTI gap
            r_mk = 1.6
            add_poly(
                [(x_arr, ym_warn + r_mk), (x_arr + r_mk, ym_warn), (x_arr, ym_warn - r_mk), (x_arr - r_mk, ym_warn)],
                "TCC_FAULT",
                close=True,
                color=1,
                stroke="#dc2626",
                sw=0.38,
            )
            tag_prefix = "失配交叉!" if is_crossover else "级差不足!"
            lbl_cti = f"{tag_prefix} Δt={margin_s:.2f}s (<CTI={cti_s:.2f}s)"
            y_mid_cti = min(py1 - 5.0, max(py0 + 4.0, ym_warn + 2.2 + 5.0 * p_idx))
            if x_arr - px0 >= 58.0:
                add_text(lbl_cti, x_arr - 2.8, y_mid_cti, 2.1, "TCC_FAULT", align="right", fill="#dc2626", color=1)
            else:
                add_text(lbl_cti, min(px1 - 54.0, x_arr + 2.8), y_mid_cti, 2.1, "TCC_FAULT", align="left", fill="#dc2626", color=1)
            warn_msg = lbl_cti

        cti_annotations.append(
            {
                "downstream_id": pe["downstream_id"],
                "upstream_id": pe["upstream_id"],
                "current_ka": round(ann_curr_ka, 4),
                "t_downstream_s": tdn,
                "t_upstream_s": tup,
                "margin_s": margin_s,
                "cti_required_s": cti_s,
                "selective": is_selective,
                "crossover": is_crossover,
                "warning": warn_msg,
            }
        )

    # 6. Right-hand Relay Setting & Grading Schedule [254..406, 56..266]
    sx0, sx1 = 254.0, 406.0
    row_h = 8.5
    sched_rows: list[str] = [
        f"判据标准: IEC 60255-151  |  要求级差 CTI >= {cti_s:.2f} s",
        f"故障电流范围: Ik,min={ik_min_a / 1000.0:.2f}kA ~ Ik,max={ik_max_a / 1000.0:.2f}kA",
    ]
    for r in relays:
        sched_rows.append(
            f"[{r['id']}] {r['name']} | {r['curve']} | Ip={r['pickup_current_a']:.0f}A | TMS={r['tms']:.3f}"
        )
    for pe in pairs:
        verdict = "合格(SELECTIVE)" if pe["coordinated"] else "失配(UNSELECTIVE)"
        mm_val = pe["min_margin_s"]
        mm_str = f"{mm_val:.3f}s" if mm_val is not None else "N/A"
        sched_rows.append(f"{pe['downstream_id']}->{pe['upstream_id']}: Δt_min={mm_str} [{verdict}]")

    tot_sh = (len(sched_rows) + 1) * row_h
    sy1_box = 256.0
    sy0_box = max(54.0, sy1_box - tot_sh)
    eff_rh = (sy1_box - sy0_box) / float(len(sched_rows) + 1)
    add_poly([(sx0, sy0_box), (sx1, sy0_box), (sx1, sy1_box), (sx0, sy1_box)], "SCHEDULE", close=True, stroke="#333", sw=0.35)
    add_line(sx0, sy1_box - eff_rh, sx1, sy1_box - eff_rh, "SCHEDULE", stroke="#333", sw=0.30)
    add_text("继电保护反时限整定与级差校核表", sx0 + 3.0, sy1_box - 0.72 * eff_rh, 2.6)
    for idx_r, r_str in enumerate(sched_rows):
        ry_r = sy1_box - (idx_r + 2) * eff_rh
        if idx_r < len(sched_rows) - 1:
            add_line(sx0, ry_r, sx1, ry_r, "SCHEDULE", stroke="#777", sw=0.18)
        add_text(r_str[:46], sx0 + 2.5, ry_r + 0.25 * eff_rh, 2.05)

    # 7. Bottom-right GB Title Block [250..410, 10..46]
    add_poly([(250, 10), (410, 10), (410, 46), (250, 46)], "TITLE", close=True, stroke="#111", sw=0.50)
    add_line(250, 28, 410, 28, "TITLE", stroke="#111", sw=0.25)
    add_text("继电保护反时限配合曲线图 (TCC)", 255.0, 33.5, 3.0, "TITLE", is_titleblock=True)
    verdict_tb = "PASSED" if tcc_res["coordinated"] else "FAILED"
    add_text(
        f"图号: ELEC-TCC-01   CTI>={cti_s:.2f}s   校核: {verdict_tb}   A3",
        255.0,
        16.5,
        2.3,
        "TEXT",
        is_titleblock=True,
    )

    dxf_out_str: str | None = None
    audit_err_cnt = 0
    if output_dxf_path is not None:
        dp = Path(output_dxf_path).expanduser().resolve()
        dp.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="wb", dir=dp.parent, prefix=f".{dp.stem}-", suffix=".dxf", delete=False) as tf:
            tmp_d = Path(tf.name)
        try:
            save_dxf(doc, tmp_d)
            aud = ezdxf.readfile(tmp_d).audit()
            audit_err_cnt = len(aud.errors)
            if aud.has_errors:
                raise RuntimeError(f"TCC DXF failed ezdxf.audit() with {audit_err_cnt} errors")
            os.replace(tmp_d, dp)
        finally:
            tmp_d.unlink(missing_ok=True)
        dxf_out_str = str(dp)

    svg_doc = "\n".join(
        [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}mm" height="{H}mm" viewBox="0 0 {W} {H}">',
            '<rect width="100%" height="100%" fill="#ffffff"/>',
            *svg_elems,
            "</svg>",
        ]
    )
    svg_out_str: str | None = None
    if output_svg_path is not None:
        sp = Path(output_svg_path).expanduser().resolve()
        sp.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=sp.parent, prefix=f".{sp.stem}-", suffix=".svg", delete=False) as tf_s:
            tmp_s = Path(tf_s.name)
            tf_s.write(svg_doc)
            tf_s.flush()
        try:
            os.replace(tmp_s, sp)
        finally:
            tmp_s.unlink(missing_ok=True)
        svg_out_str = str(sp)

    return {
        "schema_version": "cad-tcc-plot/v1",
        "standard": "IEC 60255-151",
        "status": tcc_res["status"],
        "coordinated": tcc_res["coordinated"],
        "cti_s": cti_s,
        "min_margin_s": tcc_res["min_margin_s"],
        "dxf_path": dxf_out_str,
        "svg_path": svg_out_str,
        "plot_bounds_mm": [px0, py0, px1, py1],
        "current_range_a": [i_min_plot, i_max_plot],
        "time_range_s": [t_min_plot, t_max_plot],
        "curve_count": len(plotted_curves),
        "curves": plotted_curves,
        "cti_annotations": cti_annotations,
        "audit_error_count": audit_err_cnt,
        "tcc_evaluation": tcc_res,
    }
