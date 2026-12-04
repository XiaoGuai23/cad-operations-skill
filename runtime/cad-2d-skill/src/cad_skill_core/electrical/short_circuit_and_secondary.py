"""IEC 60909 / DL/T 5222 Short-Circuit Calculation, Breaker Stability Check & Secondary Control Schematic DXF.

Extends electrical primary SLD drafting with:
1. Three-phase symmetrical short-circuit current (Ik''), peak impulse current (ip), short-circuit MVA (Sk''),
   thermal equivalent (Ith^2 * t), and circuit-breaker / busbar dynamic & thermal stability verification;
2. Standard DC110V/220V circuit-breaker trip/close anti-pumping secondary control schematic + terminal block DXF.
"""

from __future__ import annotations

from collections.abc import Mapping
import math
from pathlib import Path
from typing import Any

import ezdxf


def compute_short_circuit_and_breaker_check(spec: Mapping[str, Any]) -> dict[str, Any]:
    """Compute IEC 60909 / DL/T 5222 3-phase short-circuit currents and verify switchgear stability.

    Supported `spec` keys:
      - `hv_voltage_kv`: float (default 110.0)
      - `lv_voltage_kv`: float (default 10.5)
      - `system_short_circuit_mva`: float (default 3500.0)
      - `system_x_over_r`: float (default 12.0)
      - `transformer_mva`: float (default 50.0)
      - `transformer_uk_pct`: float (default 10.5)
      - `transformer_load_loss_kw`: float (default 195.0)
      - `parallel_transformers`: int (default 1)
      - `fault_clearing_time_s`: float (default 0.5)
      - `voltage_factor_c`: float (default 1.05 for >=35kV, 1.05/1.10 per IEC 60909)
      - `hv_breaker`: {"model": str, "rated_breaking_ka": float, "rated_peak_ka": float, "rated_thermal_ka": float, "thermal_time_s": float}
      - `lv_breaker`: {"model": str, "rated_breaking_ka": float, "rated_peak_ka": float, "rated_thermal_ka": float, "thermal_time_s": float}
    """
    u_hv = float(spec.get("hv_voltage_kv", 110.0))
    u_lv = float(spec.get("lv_voltage_kv", 10.5))
    s_sys = float(spec.get("system_short_circuit_mva", 3500.0))
    xr_sys = max(1.0, float(spec.get("system_x_over_r", 12.0)))
    s_tr = float(spec.get("transformer_mva", 50.0))
    uk_pct = float(spec.get("transformer_uk_pct", 10.5))
    pk_kw = float(spec.get("transformer_load_loss_kw", 195.0))
    n_par = max(1, int(spec.get("parallel_transformers", 1)))
    t_clear = max(0.05, float(spec.get("fault_clearing_time_s", 0.5)))
    c_fac = float(spec.get("voltage_factor_c", 1.10 if u_hv > 1.0 else 1.05))

    if u_hv <= 0 or u_lv <= 0 or s_sys <= 0 or s_tr <= 0 or uk_pct <= 0:
        raise ValueError("voltages, MVA ratings, and transformer uk_pct must all be positive")

    # 1. HV bus fault (K1)
    z_sys_hv = (c_fac * u_hv * u_hv) / s_sys
    r_sys_hv = z_sys_hv / math.sqrt(1.0 + xr_sys * xr_sys)
    x_sys_hv = r_sys_hv * xr_sys
    ik_hv_ka = (c_fac * u_hv) / (math.sqrt(3.0) * z_sys_hv)
    kappa_hv = 1.02 + 0.98 * math.exp(-3.0 * (r_sys_hv / max(x_sys_hv, 1e-9)))
    ip_hv_ka = kappa_hv * math.sqrt(2.0) * ik_hv_ka
    sk_hv_mva = math.sqrt(3.0) * u_hv * ik_hv_ka
    i2t_hv = (ik_hv_ka**2) * (t_clear + 0.05)

    # 2. LV bus fault (K2) referred to u_lv
    ratio_sq = (u_lv / u_hv) ** 2
    r_sys_lv = r_sys_hv * ratio_sq
    x_sys_lv = x_sys_hv * ratio_sq

    ur_pct = (pk_kw / (10.0 * s_tr)) if s_tr > 0 else 0.4
    ux_pct = math.sqrt(max(0.1, uk_pct * uk_pct - ur_pct * ur_pct))
    # IEC 60909 transformer impedance correction KT
    kt = 0.95 * c_fac / (1.0 + 0.6 * (ux_pct / 100.0))
    r_tr_lv = kt * (ur_pct / 100.0) * (u_lv * u_lv / s_tr) / n_par
    x_tr_lv = kt * (ux_pct / 100.0) * (u_lv * u_lv / s_tr) / n_par

    r_tot_lv = r_sys_lv + r_tr_lv
    x_tot_lv = x_sys_lv + x_tr_lv
    z_tot_lv = math.hypot(r_tot_lv, x_tot_lv)
    ik_lv_ka = (c_fac * u_lv) / (math.sqrt(3.0) * z_tot_lv)
    kappa_lv = 1.02 + 0.98 * math.exp(-3.0 * (r_tot_lv / max(x_tot_lv, 1e-9)))
    ip_lv_ka = kappa_lv * math.sqrt(2.0) * ik_lv_ka
    sk_lv_mva = math.sqrt(3.0) * u_lv * ik_lv_ka
    i2t_lv = (ik_lv_ka**2) * (t_clear + 0.05)

    def _verify_breaker(bus_label: str, ik_ka: float, ip_ka: float, i2t: float, cfg: Mapping[str, Any] | None, default_brk_ka: float) -> dict[str, Any]:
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
        if t_th <= 0:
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
            "rated_thermal_ka": round(i_th, 3),
            "thermal_time_s": round(t_th, 3),
            "rated_thermal_time_s": round(t_th, 3),
            "adopted_thermal_time_s": round(t_th, 3),
            "demand_i2t_ka2s": round(i2t, 2),
            "capacity_i2t_ka2s": round(cap_i2t, 2),
        }

    hv_check = _verify_breaker("HV", ik_hv_ka, ip_hv_ka, i2t_hv, spec.get("hv_breaker"), 40.0)
    lv_check = _verify_breaker("LV", ik_lv_ka, ip_lv_ka, i2t_lv, spec.get("lv_breaker"), 31.5)
    overall_passed = hv_check["passed"] and lv_check["passed"]

    return {
        "standard": "IEC 60909 / DL/T 5222",
        "status": "passed" if overall_passed else "failed",
        "hv_fault_k1": {
            "voltage_kv": u_hv,
            "ik_initial_ka": round(ik_hv_ka, 3),
            "kappa": round(kappa_hv, 4),
            "ip_peak_ka": round(ip_hv_ka, 3),
            "sk_mva": round(sk_hv_mva, 2),
            "thermal_i2t_ka2s": round(i2t_hv, 2),
        },
        "lv_fault_k2": {
            "voltage_kv": u_lv,
            "parallel_transformers": n_par,
            "impedance_ohm": round(z_tot_lv, 5),
            "ik_initial_ka": round(ik_lv_ka, 3),
            "kappa": round(kappa_lv, 4),
            "ip_peak_ka": round(ip_lv_ka, 3),
            "sk_mva": round(sk_lv_mva, 2),
            "thermal_i2t_ka2s": round(i2t_lv, 2),
        },
        "breaker_checks": {"hv": hv_check, "lv": lv_check},
    }


def generate_secondary_control_dxf(
    output_dxf: Path | str,
    *,
    bay_name: str = "110kV 出线1回断路器",
    dc_voltage_v: int = 220,
    drawing_no: str = "ELEC-SEC-01",
) -> dict[str, Any]:
    """Generate an audited A3 DXF of a circuit-breaker trip/close anti-pumping control loop + terminal strip."""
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
    x_left, x_right = 45.0, 255.0
    msp.add_line((x_left, y_pos), (x_right, y_pos), dxfattribs={"layer": "DC_BUS"})
    msp.add_line((x_left, y_neg), (x_right, y_neg), dxfattribs={"layer": "DC_BUS"})
    msp.add_text(f"+KM (DC{dc_voltage_v}V)", dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 3.5}).set_placement((x_left, y_pos + 3.0))
    msp.add_text(f"-KM (DC{dc_voltage_v}V)", dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 3.5}).set_placement((x_left, y_neg - 6.0))
    msp.add_text(f"{bay_name} 控制及防跳二次原理图", dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 5.0}).set_placement((75.0, 268.0))

    branches = [
        (75.0, "合闸回路", "SA(1-3)", "QF2(常闭)", "HQ(合闸线圈)"),
        (135.0, "防跳保持", "TBJ-I(电流)", "TBJ1(自保持)", "TBJ-U(电压)"),
        (195.0, "跳闸回路", "SA(5-7)/保护TJ", "QF1(常开)", "TQ(跳闸线圈)"),
        (240.0, "位置监视", "TWJ(跳位)", "HWJ(合位)", "信号灯 HG/HR"),
    ]
    for bx, btitle, top_sym, mid_sym, coil_sym in branches:
        msp.add_text(btitle, dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 2.8}).set_placement((bx - 12.0, y_pos + 8.0))
        # Vertical wires and 3 series elements per branch
        msp.add_line((bx, y_pos), (bx, 208.0), dxfattribs={"layer": "WIRE"})
        # Contact 1
        msp.add_line((bx, 208.0), (bx + 4.5, 196.0), dxfattribs={"layer": "EQUIP"})
        msp.add_text(top_sym, dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 2.5}).set_placement((bx + 6.0, 200.0))
        msp.add_line((bx, 195.0), (bx, 162.0), dxfattribs={"layer": "WIRE"})
        # Auxiliary contact 2
        msp.add_line((bx - 3.0, 162.0), (bx + 3.0, 162.0), dxfattribs={"layer": "EQUIP"})
        msp.add_line((bx - 3.0, 154.0), (bx + 3.0, 154.0), dxfattribs={"layer": "EQUIP"})
        msp.add_line((bx - 2.5, 154.0), (bx + 2.5, 162.0), dxfattribs={"layer": "EQUIP"})
        msp.add_text(mid_sym, dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 2.5}).set_placement((bx + 6.0, 156.0))
        msp.add_line((bx, 154.0), (bx, 114.0), dxfattribs={"layer": "WIRE"})
        # Relay / Coil rectangle
        msp.add_lwpolyline(
            [(bx - 6.0, 96.0), (bx + 6.0, 96.0), (bx + 6.0, 114.0), (bx - 6.0, 114.0), (bx - 6.0, 96.0)],
            dxfattribs={"layer": "EQUIP"},
        )
        msp.add_text(coil_sym, dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 2.5}).set_placement((bx + 7.5, 103.0))
        msp.add_line((bx, 96.0), (bx, y_neg), dxfattribs={"layer": "WIRE"})

    # Right-side Terminal Strip Schedule (端子排 1XD: 1..12)
    tx0, ty0, tw, row_h = 285.0, 62.0, 115.0, 14.0
    terminal_rows = [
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
    ]
    total_h = (len(terminal_rows) + 1) * row_h
    msp.add_text("端子排接线表 (1XD)", dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 3.8}).set_placement((tx0 + 28.0, ty0 + total_h + 4.0))
    msp.add_lwpolyline(
        [(tx0, ty0), (tx0 + tw, ty0), (tx0 + tw, ty0 + total_h), (tx0, ty0 + total_h), (tx0, ty0)],
        dxfattribs={"layer": "TERMINAL"},
    )
    col_xs = [tx0 + 22.0, tx0 + 44.0, tx0 + 96.0]
    for cx in col_xs:
        msp.add_line((cx, ty0), (cx, ty0 + total_h), dxfattribs={"layer": "TERMINAL"})

    headers = [("端子号", tx0 + 3.0), ("回路名", tx0 + 24.0), ("去向说明", tx0 + 47.0), ("线号", tx0 + 98.5)]
    hy = ty0 + total_h - row_h + 4.5
    msp.add_line((tx0, ty0 + total_h - row_h), (tx0 + tw, ty0 + total_h - row_h), dxfattribs={"layer": "TERMINAL"})
    for htxt, hx in headers:
        msp.add_text(htxt, dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 2.7}).set_placement((hx, hy))

    for r_idx, (tno, cname, desc, wno) in enumerate(terminal_rows):
        ry = ty0 + total_h - (r_idx + 2) * row_h
        if r_idx < len(terminal_rows) - 1:
            msp.add_line((tx0, ry), (tx0 + tw, ry), dxfattribs={"layer": "TERMINAL"})
        msp.add_circle((tx0 + 20.0, ry + 0.5 * row_h), 1.1, dxfattribs={"layer": "TERMINAL"})
        msp.add_text(tno, dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 2.4}).set_placement((tx0 + 2.0, ry + 4.5))
        msp.add_text(cname, dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 2.4}).set_placement((tx0 + 23.5, ry + 4.5))
        msp.add_text(desc, dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 2.3}).set_placement((tx0 + 45.5, ry + 4.5))
        msp.add_text(wno, dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 2.4}).set_placement((tx0 + 99.0, ry + 4.5))

    # Bottom-right title block (180 x 36)
    tbx, tby = W - 190.0, 10.0
    msp.add_lwpolyline([(tbx, tby), (W - 10.0, tby), (W - 10.0, tby + 36.0), (tbx, tby + 36.0), (tbx, tby)], dxfattribs={"layer": "FRAME"})
    msp.add_line((tbx, tby + 18.0), (W - 10.0, tby + 18.0), dxfattribs={"layer": "FRAME"})
    msp.add_text(f"图名: {bay_name}二次控制及端子排图", dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 3.2}).set_placement((tbx + 6.0, tby + 24.0))
    msp.add_text(f"图号: {drawing_no}   控制电压: DC{dc_voltage_v}V   图幅: A3", dxfattribs={"layer": "TEXT", "style": "SEC_ZH", "height": 2.8}).set_placement((tbx + 6.0, tby + 6.5))

    doc.saveas(out_path)
    reopened = ezdxf.readfile(out_path)
    auditor = reopened.audit()

    return {
        "status": "passed" if len(auditor.errors) == 0 else "failed",
        "dxf_path": str(out_path),
        "bay_name": bay_name,
        "dc_voltage_v": dc_voltage_v,
        "terminal_count": len(terminal_rows),
        "entity_count": len(list(reopened.modelspace())),
        "audit_error_count": len(auditor.errors),
    }
