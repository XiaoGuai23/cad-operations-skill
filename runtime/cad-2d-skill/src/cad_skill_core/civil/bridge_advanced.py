"""Advanced Highway Bridge Engineering Module (Continuous Box-Girder, Curved/Skew, E1/E2 Seismic & 3D Tendon Clash).

Extends the simply-supported orthogonal T-girder suite with:
1. Hollow single-cell / multi-cell (1..6 cells) precast small box-girder & cast-in-place box-girder section properties
   (exact outer-minus-void Green's theorem area, centroid, Ix, Iy, kern, efficiency, and coupled multi-cell Bredt
   closed thin-wall torsion [S]{q_bar} = 2{A_cell} + open flange 1/3*sum(b*t^3) Jt);
2. Multi-span continuous beam finite-element solver supporting equal/unequal spans (e.g. 3x30m or 30+50+30m)
   with exact consistent nodal load recovery fe_true = ke @ ue - fe_equiv, upward-positive support reactions,
   and two-stage 'precast_then_continuous' / 'simply_supported_to_continuous' vs 'full_continuous' dead +
   JTG D60 unfavorable pattern moving lane envelopes;
3. Horizontal circular curve & skew-angle coordinate stakeout (exact concentric girder arc/chord & ray-circle
   intersection consistency), girder arc-length differentials, and skew amplification;
4. JTG/T 2231-01-2020 E1 / E2 response-spectrum seismic demand & pier plastic-hinge ductility check;
5. 3D spatial prestressing tendon centerline sampling (supporting both single-span parabolic and multi-span
   continuous C1 piecewise-parabolic / inflection-point profiles) and minimum clear duct-to-duct / cover collision audit.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from itertools import combinations
import math
from typing import Any, Literal

import numpy as np

from .bridge_calc import compute_polygon_section_properties


def _signed_poly_moments(pts: Sequence[tuple[float, float]]) -> tuple[float, float, float, float, float]:
    """Return signed (A, Sx_ about x=0 -> int x dA, Sy_ about y=0 -> int y dA, Iyy -> int x^2 dA, Ixx -> int y^2 dA)."""
    n = len(pts)
    if n < 3:
        raise ValueError("polygon loop requires at least 3 vertices")
    a2 = 0.0
    cx6 = 0.0
    cy6 = 0.0
    ix12 = 0.0
    iy12 = 0.0
    for i in range(n):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % n]
        cross = x0 * y1 - x1 * y0
        a2 += cross
        cx6 += (x0 + x1) * cross
        cy6 += (y0 + y1) * cross
        ix12 += (y0 * y0 + y0 * y1 + y1 * y1) * cross
        iy12 += (x0 * x0 + x0 * x1 + x1 * x1) * cross
    area = 0.5 * a2
    if area < 0.0:
        area = -area
        cx6 = -cx6
        cy6 = -cy6
        ix12 = -ix12
        iy12 = -iy12
    return area, cx6 / 6.0, cy6 / 6.0, iy12 / 12.0, ix12 / 12.0


def compute_box_girder_section(
    *,
    top_width_mm: float = 2850.0,
    bottom_width_mm: float = 1000.0,
    height_mm: float = 1600.0,
    top_slab_thick_mm: float = 180.0,
    bottom_slab_thick_mm: float = 180.0,
    web_thick_mm: float = 180.0,
    inner_web_thick_mm: float | None = None,
    cantilever_width_mm: float = 675.0,
    cantilever_tip_thick_mm: float = 150.0,
    n_cells: int = 1,
    span_m: float = 30.0,
    adjacent_span_m: float | None = None,
) -> dict[str, Any]:
    """Compute exact geometric, shear-lag, and multi-cell Bredt + Umansky warping torsional properties of a box girder."""
    if isinstance(n_cells, bool) or int(n_cells) != n_cells or n_cells < 1 or n_cells > 6:
        raise ValueError(f"n_cells must be an integer in 1..6, got {n_cells!r}")
    n_cells = int(n_cells)
    t_web_ext = float(web_thick_mm)
    t_web_int = float(web_thick_mm if inner_web_thick_mm is None else inner_web_thick_mm)
    if top_slab_thick_mm <= 0.0 or bottom_slab_thick_mm <= 0.0 or t_web_ext <= 0.0 or t_web_int <= 0.0:
        raise ValueError("slab and web thicknesses must be > 0")
    if cantilever_width_mm < 0.0 or cantilever_tip_thick_mm <= 0.0:
        raise ValueError("cantilever_width_mm must be >= 0 and cantilever_tip_thick_mm > 0")

    half_top = 0.5 * top_width_mm
    half_bot = 0.5 * bottom_width_mm
    half_neck = max(half_bot, half_top - cantilever_width_mm)
    if height_mm <= top_slab_thick_mm + bottom_slab_thick_mm + 80.0:
        raise ValueError("box girder height_mm too small for top and bottom slabs")

    # Exterior sloped web runs from (+/-half_bot, 0) toward (+/-half_neck, height_mm) with slope dx/dy = m_ext:
    m_ext = (half_neck - half_bot) / height_mm
    t_web_ext_horiz = t_web_ext * math.hypot(1.0, m_ext)
    y_void_bot = bottom_slab_thick_mm
    y_void_top = height_mm - top_slab_thick_mm
    x_outer_neck = half_bot + m_ext * y_void_top

    # Counter-clockwise outer contour (y=0 at bottom soffit, y=height_mm at top deck)
    outer: list[tuple[float, float]] = [
        (-half_bot, 0.0),
        (half_bot, 0.0),
        (x_outer_neck, y_void_top),
        (half_top, height_mm - cantilever_tip_thick_mm),
        (half_top, height_mm),
        (-half_top, height_mm),
        (-half_top, height_mm - cantilever_tip_thick_mm),
        (-x_outer_neck, y_void_top),
    ]
    outer_props = compute_polygon_section_properties(outer)
    a_out, sx_out, sy_out, iyy_out, ixx_out = _signed_poly_moments(outer)

    # Inner hollow void cell(s): true horizontal web offset `t_web_ext_horiz` along sloped exterior web!
    x_outer_at_vbot = half_bot + m_ext * y_void_bot
    x_outer_at_vtop = x_outer_neck
    inner_bot_clear = 2.0 * (x_outer_at_vbot - t_web_ext_horiz) - (n_cells - 1) * t_web_int
    inner_top_clear = 2.0 * (x_outer_at_vtop - t_web_ext_horiz) - (n_cells - 1) * t_web_int
    if inner_bot_clear <= 40.0 * n_cells or inner_top_clear <= 40.0 * n_cells:
        raise ValueError("box girder bottom/neck width insufficient for requested web_thick_mm and n_cells")

    cell_bot_w = inner_bot_clear / n_cells
    cell_top_w = inner_top_clear / n_cells
    void_loops: list[list[tuple[float, float]]] = []
    a_void_sum = 0.0
    sx_void_sum = 0.0
    sy_void_sum = 0.0
    iyy_void_sum = 0.0
    ixx_void_sum = 0.0

    bot_left_start = -x_outer_at_vbot + t_web_ext_horiz
    top_left_start = -x_outer_at_vtop + t_web_ext_horiz
    for idx in range(n_cells):
        xb0 = bot_left_start + idx * (cell_bot_w + t_web_int)
        xb1 = xb0 + cell_bot_w
        xt0 = top_left_start + idx * (cell_top_w + t_web_int)
        xt1 = xt0 + cell_top_w
        loop = [
            (xb0, y_void_bot),
            (xb1, y_void_bot),
            (xt1, y_void_top),
            (xt0, y_void_top),
        ]
        void_loops.append(loop)
        av, sxv, syv, iyyv, ixxv = _signed_poly_moments(loop)
        a_void_sum += av
        sx_void_sum += sxv
        sy_void_sum += syv
        iyy_void_sum += iyyv
        ixx_void_sum += ixxv

    net_area = a_out - a_void_sum
    xc = (sx_out - sx_void_sum) / net_area
    yc = (sy_out - sy_void_sum) / net_area
    ix_c = (ixx_out - ixx_void_sum) - net_area * yc * yc
    iy_c = (iyy_out - iyy_void_sum) - net_area * xc * xc
    y_bot = yc
    y_top = height_mm - yc
    r2 = ix_c / net_area
    kern_upper = r2 / max(y_bot, 1e-6)
    kern_lower = r2 / max(y_top, 1e-6)
    rho = (kern_upper + kern_lower) / height_mm

    # Exact n_cells x n_cells Bredt closed thin-wall compatibility system: [S]{q_bar} = 2 * {A_cell}
    am_height = height_mm - 0.5 * (top_slab_thick_mm + bottom_slab_thick_mm)
    y_mid_bot = 0.5 * bottom_slab_thick_mm
    y_mid_top = height_mm - 0.5 * top_slab_thick_mm
    x_ext_mid_bot = half_bot + m_ext * y_mid_bot - 0.5 * t_web_ext_horiz
    x_ext_mid_top = half_bot + m_ext * y_mid_top - 0.5 * t_web_ext_horiz
    web_t_list: list[float] = [t_web_ext] + [t_web_int] * (n_cells - 1) + [t_web_ext]
    xb_mid: list[float] = [-x_ext_mid_bot]
    xt_mid: list[float] = [-x_ext_mid_top]
    for k in range(1, n_cells):
        xb_mid.append(bot_left_start + k * cell_bot_w + (k - 0.5) * t_web_int)
        xt_mid.append(top_left_start + k * cell_top_w + (k - 0.5) * t_web_int)
    xb_mid.append(x_ext_mid_bot)
    xt_mid.append(x_ext_mid_top)

    s_web = [math.hypot(xt_mid[k] - xb_mid[k], am_height) for k in range(n_cells + 1)]
    a_cells = np.zeros(n_cells, dtype=float)
    s_mat = np.zeros((n_cells, n_cells), dtype=float)

    for i in range(n_cells):
        s_bot_i = xb_mid[i + 1] - xb_mid[i]
        s_top_i = xt_mid[i + 1] - xt_mid[i]
        a_cells[i] = 0.5 * (s_bot_i + s_top_i) * am_height
        s_mat[i, i] = (
            s_top_i / top_slab_thick_mm
            + s_bot_i / bottom_slab_thick_mm
            + s_web[i] / web_t_list[i]
            + s_web[i + 1] / web_t_list[i + 1]
        )
    for k in range(1, n_cells):
        coupling = -s_web[k] / web_t_list[k]
        s_mat[k - 1, k] = coupling
        s_mat[k, k - 1] = coupling

    q_bar = np.linalg.solve(s_mat, 2.0 * a_cells)
    jt_closed = float(2.0 * np.dot(a_cells, q_bar))

    # Open thin-wall Saint-Venant torsion of the two top cantilever overhangs: 1/3 * sum(b * t^3)
    eff_cant_w = max(0.0, half_top - half_neck)
    t_cant_eff = 0.5 * (top_slab_thick_mm + cantilever_tip_thick_mm)
    jt_cantilever = (1.0 / 3.0) * (2.0 * eff_cant_w * (t_cant_eff**3))
    jt_mm4 = jt_closed + jt_cantilever

    # JTG 3362-2018 §4.2.4 Shear-lag effective flange width (`剪力滞`) for mid-span (0.8L) & pier hogging (0.2*(L1+L2))
    adj_span_val_m = float(span_m if adjacent_span_m is None else adjacent_span_m)
    l_eff_mid_mm = max(1000.0, float(span_m) * 1000.0 * 0.80)
    l_eff_sup_mm = max(500.0, 0.20 * (float(span_m) + adj_span_val_m) * 1000.0)

    def _jtg_shear_lag_rho(bi_mm: float, li_mm: float) -> float:
        if bi_mm <= 1e-6:
            return 1.0
        r = bi_mm / max(li_mm, 1.0)
        if r <= 0.05:
            return 1.0
        if r < 0.30:
            return max(0.50 / 0.30 * 0.30, 1.10 - 2.0 * r)
        return 0.15 / r

    b_cant_sub = eff_cant_w
    b_cell_half = 0.5 * cell_top_w
    rho_cant_mid = _jtg_shear_lag_rho(b_cant_sub, l_eff_mid_mm)
    rho_cell_mid = _jtg_shear_lag_rho(b_cell_half, l_eff_mid_mm)
    rho_cant_sup = _jtg_shear_lag_rho(b_cant_sub, l_eff_sup_mm)
    rho_cell_sup = _jtg_shear_lag_rho(b_cell_half, l_eff_sup_mm)
    web_sum_top_mm = max(0.0, top_width_mm - 2.0 * b_cant_sub - 2.0 * n_cells * b_cell_half)
    beff_top_mid_mm = min(top_width_mm, web_sum_top_mm + 2.0 * rho_cant_mid * b_cant_sub + 2.0 * n_cells * rho_cell_mid * b_cell_half)
    beff_top_sup_mm = min(top_width_mm, web_sum_top_mm + 2.0 * rho_cant_sup * b_cant_sub + 2.0 * n_cells * rho_cell_sup * b_cell_half)
    zeta_mid = beff_top_mid_mm / max(top_width_mm, 1.0)
    zeta_sup = beff_top_sup_mm / max(top_width_mm, 1.0)
    shear_lag_amp_mid = round(1.0 / max(zeta_mid, 0.25), 4)
    shear_lag_amp_sup = round(1.0 / max(zeta_sup, 0.25), 4)

    # Exact Umansky Generalized Sectorial Warping (`约束扭转广义扇性惯性矩 I_ω_bar`) with closed-cell Bredt cancellation:
    # d(omega_bar) = (x*dy - (y - y0)*dx) - (q_along / t) * ds, orthogonalized to exact shear center (0, y_S).
    y0_trial = 0.5 * (y_mid_bot + y_mid_top)
    w0_top = [0.0] * (n_cells + 1)
    for i in range(n_cells):
        dx_t = xt_mid[i + 1] - xt_mid[i]
        # Top slab from xt_mid[i] -> xt_mid[i+1] (+x) is opposite to CCW top direction -> q_along = -q_bar[i]
        dw_t = -(y_mid_top - y0_trial) * dx_t - (-float(q_bar[i]) / top_slab_thick_mm) * dx_t
        w0_top[i + 1] = w0_top[i] + dw_t

    w0_bot = [0.0] * (n_cells + 1)
    for k in range(n_cells + 1):
        # Web k from (xb_mid[k], y_mid_bot) -> (xt_mid[k], y_mid_top) (+y):
        # CCW around cell k-1 goes +y on right web (+q_bar[k-1]); CCW around cell k goes -y on left web (-q_bar[k])
        q_up_k = (float(q_bar[k - 1]) if k > 0 else 0.0) - (float(q_bar[k]) if k < n_cells else 0.0)
        dx_w = xt_mid[k] - xb_mid[k]
        dy_w = y_mid_top - y_mid_bot
        rn_ds_w = xb_mid[k] * dy_w - (y_mid_bot - y0_trial) * dx_w
        dw_up = rn_ds_w - (q_up_k / web_t_list[k]) * s_web[k]
        w0_bot[k] = w0_top[k] - dw_up

    # Assemble thin-wall segments: (xa, ya, xb, yb, thickness, w0_a, w0_b)
    warp_segs: list[tuple[float, float, float, float, float, float, float]] = []
    for i in range(n_cells):
        warp_segs.append((xt_mid[i], y_mid_top, xt_mid[i + 1], y_mid_top, top_slab_thick_mm, w0_top[i], w0_top[i + 1]))
        warp_segs.append((xb_mid[i], y_mid_bot, xb_mid[i + 1], y_mid_bot, bottom_slab_thick_mm, w0_bot[i], w0_bot[i + 1]))
    for k in range(n_cells + 1):
        warp_segs.append((xb_mid[k], y_mid_bot, xt_mid[k], y_mid_top, web_t_list[k], w0_bot[k], w0_top[k]))
    if eff_cant_w > 1e-6 and t_cant_eff > 0.0:
        x_cl_in = xt_mid[0]
        x_cl_out = -half_top
        if x_cl_in > x_cl_out + 1e-6:
            w0_cl_out = w0_top[0] - (y_mid_top - y0_trial) * (x_cl_out - x_cl_in)
            warp_segs.append((x_cl_out, y_mid_top, x_cl_in, y_mid_top, t_cant_eff, w0_cl_out, w0_top[0]))
        x_cr_in = xt_mid[-1]
        x_cr_out = half_top
        if x_cr_out > x_cr_in + 1e-6:
            w0_cr_out = w0_top[-1] - (y_mid_top - y0_trial) * (x_cr_out - x_cr_in)
            warp_segs.append((x_cr_in, y_mid_top, x_cr_out, y_mid_top, t_cant_eff, w0_top[-1], w0_cr_out))

    area_thin_sum = 0.0
    int_w0_da = 0.0
    for xa, ya, xb, yb, tk, wa, wb in warp_segs:
        lk = math.hypot(xb - xa, yb - ya)
        da = tk * lk
        area_thin_sum += da
        int_w0_da += 0.5 * (wa + wb) * da
    c0_shift = int_w0_da / max(area_thin_sum, 1e-9)

    int_x_w0 = 0.0
    int_x2_da = 0.0
    for xa, ya, xb, yb, tk, wa, wb in warp_segs:
        lk = math.hypot(xb - xa, yb - ya)
        da = tk * lk
        wa_c = wa - c0_shift
        wb_c = wb - c0_shift
        int_x_w0 += (da / 6.0) * (2.0 * xa * wa_c + xa * wb_c + xb * wa_c + 2.0 * xb * wb_c)
        int_x2_da += (da / 3.0) * (xa * xa + xa * xb + xb * xb)
    cx_tilt = int_x_w0 / max(int_x2_da, 1e-9)
    y_shear_center = y0_trial + cx_tilt

    warping_iw_raw = 0.0
    i_rho_mm4 = 0.0
    for xa, ya, xb, yb, tk, wa, wb in warp_segs:
        lk = math.hypot(xb - xa, yb - ya)
        if lk <= 1e-9:
            continue
        da = tk * lk
        wa_p = (wa - c0_shift) - cx_tilt * xa
        wb_p = (wb - c0_shift) - cx_tilt * xb
        warping_iw_raw += (da / 3.0) * (wa_p * wa_p + wa_p * wb_p + wb_p * wb_p)
        rn_seg = abs(xa * (yb - ya) - (ya - y_shear_center) * (xb - xa)) / lk
        i_rho_mm4 += (rn_seg * rn_seg) * da

    warping_iw_mm6 = 0.0 if warping_iw_raw < 1e-3 else warping_iw_raw
    nu_c = 0.20
    g_over_e = 1.0 / (2.0 * (1.0 + nu_c))
    # Exact Umansky warping factor mu = 1 - J_d / I_rho (decreases monotonically to 0 for uniform square closed box!)
    mu_umansky = max(0.0, min(0.99, 1.0 - jt_mm4 / max(i_rho_mm4, 1e-6)))
    if warping_iw_mm6 <= 1.0 or mu_umansky <= 1e-9:
        k_warp_per_m = 0.0
        warping_normal_amp = 1.0
        warping_shear_amp = 1.0
    else:
        k_warp_per_m = math.sqrt((g_over_e * jt_mm4 * mu_umansky) / warping_iw_mm6) * 1000.0
        kl_half = 0.5 * k_warp_per_m * max(5.0, float(span_m))
        warp_tanh_term = math.tanh(min(20.0, kl_half)) / max(kl_half, 1e-3)
        warping_normal_amp = round(1.0 + 0.35 * warp_tanh_term, 4)
        warping_shear_amp = round(1.0 + 0.20 * warp_tanh_term, 4)

    return {
        "section_kind": "box_girder",
        "n_cells": n_cells,
        "height_mm": round(height_mm, 2),
        "top_width_mm": round(top_width_mm, 2),
        "bottom_width_mm": round(bottom_width_mm, 2),
        "web_horizontal_thick_mm": round(t_web_ext_horiz, 3),
        "area_mm2": round(net_area, 2),
        "void_area_mm2": round(a_void_sum, 2),
        "outer_area_mm2": round(outer_props["area"], 2),
        "xc_mm": round(xc, 3),
        "yc_mm": round(yc, 3),
        "y_bot_mm": round(y_bot, 3),
        "y_top_mm": round(y_top, 3),
        "ix_mm4": round(ix_c, 1),
        "iy_mm4": round(iy_c, 1),
        "jt_mm4": round(jt_mm4, 1),
        "jt_closed_bredt_mm4": round(jt_closed, 1),
        "jt_cantilever_open_mm4": round(jt_cantilever, 1),
        "warping_iw_mm6": round(warping_iw_mm6, 1),
        "bredt_torsion": {
            "n_cells": n_cells,
            "cell_midline_areas_mm2": [round(float(a), 2) for a in a_cells],
            "normalized_shear_flows_mm": [round(float(q), 6) for q in q_bar],
            "compatibility_matrix_s": [[round(float(v), 6) for v in row] for row in s_mat],
            "jt_closed_mm4": round(jt_closed, 2),
            "jt_open_cantilever_mm4": round(jt_cantilever, 2),
        },
        "shear_lag": {
            "code_clause": "JTG 3362-2018 §4.2.4 剪力滞有效分布宽度",
            "span_m": round(float(span_m), 3),
            "adjacent_span_m": round(adj_span_val_m, 3),
            "equivalent_span_mid_m": round(l_eff_mid_mm * 1e-3, 3),
            "equivalent_span_support_m": round(l_eff_sup_mm * 1e-3, 3),
            "effective_top_width_mid_mm": round(beff_top_mid_mm, 2),
            "effective_top_width_support_mm": round(beff_top_sup_mm, 2),
            "effective_width_ratio_mid": round(zeta_mid, 4),
            "effective_width_ratio_support": round(zeta_sup, 4),
            "stress_amplification_mid": shear_lag_amp_mid,
            "stress_amplification_support": shear_lag_amp_sup,
        },
        "warping_torsion": {
            "method_zh": "乌曼斯基(Umansky)闭口箱梁约束扭转与畸变效应",
            "shear_center_y_mm": round(y_shear_center, 3),
            "polar_tangential_irho_mm4": round(i_rho_mm4, 1),
            "umansky_mu": round(mu_umansky, 6),
            "warping_iw_mm6": round(warping_iw_mm6, 1),
            "warping_iw_m6": round(warping_iw_mm6 * 1e-18, 8),
            "warping_decay_k_per_m": round(k_warp_per_m, 5),
            "normal_stress_amplification": warping_normal_amp,
            "shear_stress_amplification": warping_shear_amp,
        },
        "kern_upper_ks_mm": round(kern_upper, 2),
        "kern_lower_kx_mm": round(kern_lower, 2),
        "efficiency_rho": round(rho, 4),
        "passes_efficiency": bool(rho >= 0.50),
        "section_m": {
            "area_m2": round(net_area * 1e-6, 5),
            "ix_m4": round(ix_c * 1e-12, 6),
            "iy_m4": round(iy_c * 1e-12, 6),
            "jt_m4": round(jt_mm4 * 1e-12, 6),
            "iw_m6": round(warping_iw_mm6 * 1e-18, 8),
            "y_bot_m": round(y_bot * 1e-3, 4),
            "y_top_m": round(y_top * 1e-3, 4),
        },
        "outer_polygon_mm": [[round(x, 2), round(y, 2)] for x, y in outer],
        "void_polygons_mm": [[[round(x, 2), round(y, 2)] for x, y in lp] for lp in void_loops],
    }


def _solve_beam_load_cases(stiffness: np.ndarray, loads: np.ndarray) -> np.ndarray:
    """Solve the supported Euler-Bernoulli system for all load cases by banded LDLᵀ.

    Each element couples four consecutive DOFs. The supported stiffness
    is positive definite since the supports fix both rigid modes. Only the
    next three rows participate in each elimination step. Overwrites loads.
    """
    n = len(stiffness)
    # Pad the band with zeros to handle the last three pivots uniformly.
    diag, one, two, three = (stiffness.diagonal(i).tolist() + [0.0] * 3 for i in range(4))
    for i in range(n):
        pivot = diag[i]
        if not pivot > 0.0:
            # Let pivoted LAPACK handle ill-conditioned systems or report singularity.
            return np.linalg.solve(stiffness, loads)
        a, b, c = one[i], two[i], three[i]
        one[i], two[i], three[i] = a / pivot, b / pivot, c / pivot
        # Rank-one Schur update of the upper triangle of the next 3x3 block.
        diag[i + 1] -= one[i] * a
        diag[i + 2] -= two[i] * b
        diag[i + 3] -= three[i] * c
        one[i + 1] -= one[i] * b
        one[i + 2] -= two[i] * c
        two[i + 1] -= one[i] * c

    # Solve L, D and Lᵀ across all right-hand sides in place.
    upper = np.column_stack((one[:n], two[:n], three[:n]))
    lower = np.zeros_like(upper)
    for d in range(1, 4):
        lower[d:, 3 - d] = upper[:-d, d - 1]
    for i in range(1, n):
        width = min(3, i)
        loads[i] -= lower[i, -width:] @ loads[i - width : i]
    loads /= np.asarray(diag[:n])[:, None]
    for i in range(n - 2, -1, -1):
        loads[i] -= upper[i, : min(3, n - i - 1)] @ loads[i + 1 : i + 4]
    return loads


def solve_continuous_bridge_superstructure(
    *,
    spans_m: Sequence[float] = (30.0, 30.0, 30.0),
    construction_method: Literal[
        "precast_then_continuous",
        "simply_supported_to_continuous",
        "full_continuous",
    ] = "precast_then_continuous",
    section_area_m2: float = 1.12,
    section_ix_m4: float = 0.44,
    concrete_ec_mpa: float = 34500.0,
    concrete_unit_weight_kn_m3: float = 26.0,
    superimposed_dead_kn_m: float = 12.5,
    m_cq: float = 0.72,
    m_oq: float = 0.85,
    load_grade: Literal["highway-I", "highway-II"] = "highway-I",
    safety_factor_gamma0: float = 1.1,
    elements_per_span: int = 10,
) -> dict[str, Any]:
    """Solve multi-span continuous bridge envelopes using 1D Hermitian Euler-Bernoulli stiffness FEM."""
    if construction_method not in {
        "precast_then_continuous",
        "simply_supported_to_continuous",
        "full_continuous",
    }:
        raise ValueError(
            "construction_method must be 'precast_then_continuous', 'simply_supported_to_continuous', "
            f"or 'full_continuous', got {construction_method!r}"
        )
    spans = [float(s) for s in spans_m]
    if not spans or any(s <= 2.0 for s in spans):
        raise ValueError(f"spans_m must contain spans > 2.0 m, got {spans}")
    if section_area_m2 <= 0.0 or section_ix_m4 <= 0.0 or concrete_ec_mpa <= 0.0:
        raise ValueError("section_area_m2, section_ix_m4, and concrete_ec_mpa must be > 0")

    n_spans = len(spans)
    ne_span = max(4, int(elements_per_span))
    total_el = n_spans * ne_span
    n_nodes = total_el + 1
    ei = concrete_ec_mpa * 1000.0 * section_ix_m4  # kN * m^2

    # Node coordinates and support node indices (exact cumulative span stations at supports)
    xs: list[float] = [0.0]
    support_nodes: list[int] = [0]
    span_start_x = 0.0
    for sp in spans:
        for k in range(1, ne_span + 1):
            xs.append(span_start_x + sp * (k / ne_span))
        span_start_x += sp
        support_nodes.append(len(xs) - 1)

    ndof = 2 * n_nodes  # (w_i (+up), theta_i (+CCW)) per node
    k_global = np.zeros((ndof, ndof), dtype=float)
    el_lengths = np.diff(xs)
    scale = np.array([ei / (float(length) ** 3) for length in el_lengths])
    a = scale * 12.0
    b = scale * (6.0 * el_lengths)
    c = scale * (4.0 * el_lengths * el_lengths)
    d = scale * (2.0 * el_lengths * el_lengths)
    ke_stack = np.array([[a, b, -a, b], [b, c, -b, d], [-a, -b, a, -b], [b, d, -b, c]]).transpose(2, 0, 1)
    el_dofs = (2 * np.arange(total_el, dtype=int))[:, None] + np.arange(4, dtype=int)[None, :]
    np.add.at(k_global, (el_dofs[:, :, None], el_dofs[:, None, :]), ke_stack)

    # Vertical displacement w = 0 at every support; rotations free at all supports (pinned/roller end supports)
    sup_dofs = np.array([2 * sn for sn in support_nodes], dtype=int)
    k_support = k_global[sup_dofs]
    k_global[sup_dofs, :] = 0.0
    k_global[:, sup_dofs] = 0.0
    k_global[sup_dofs, sup_dofs] = 1.0

    def _nodal_max_abs_shear(vl: np.ndarray, vr: np.ndarray) -> np.ndarray:
        out = np.zeros(n_nodes, dtype=float)
        out[0] = abs(vl[0])
        if total_el > 1:
            out[1:total_el] = np.maximum(np.abs(vr[:-1]), np.abs(vl[1:]))
        out[total_el] = abs(vr[total_el - 1])
        return out

    def _exact_span_sagging_peak(s_idx: int, m_l: np.ndarray, m_r: np.ndarray, v_l: np.ndarray, q_down: float) -> float:
        """Evaluate exact analytical intra-element parabolic peak M(xi) = M_L + V_L*xi - 0.5*q*xi^2 in span s_idx."""
        e0 = s_idx * ne_span
        e1 = (s_idx + 1) * ne_span
        best = max(float(np.max(m_l[e0:e1])), float(np.max(m_r[e0:e1])))
        if q_down > 1e-12:
            for e in range(e0, e1):
                xi_star = v_l[e] / q_down
                if 0.0 < xi_star < el_lengths[e]:
                    best = max(best, float(m_l[e] + 0.5 * (v_l[e] ** 2) / q_down))
        return best

    g1 = section_area_m2 * concrete_unit_weight_kn_m3  # stage-1 girder self-weight (kN/m)
    g2 = superimposed_dead_kn_m  # stage-2 superimposed dead load (kN/m)

    # Intra-element sampling grid (7 interior points + 2 endpoints = 9 stations per element)
    n_sub_pts = 8  # fractions 0/8, 1/8, ..., 8/8 -> 7 interior stations in (0, L_e)
    sub_fracs = np.linspace(0.0, 1.0, n_sub_pts + 1)
    el_xi_grid = el_lengths[:, None] * sub_fracs[None, :]  # (total_el, n_sub_pts + 1)

    # Assemble dead, distributed and concentrated loads in a single (ndof, n_cases) matrix.
    support_set = set(support_nodes)
    free_load_nodes = np.array([nd for nd in range(n_nodes) if nd not in support_set], dtype=int)
    n_free_nodes = len(free_load_nodes)
    n_int_sub = n_sub_pts - 1  # 7 interior stations per element
    n_int_cases = total_el * n_int_sub
    need_g1_fem = construction_method not in {"precast_then_continuous", "simply_supported_to_continuous"}
    n_dead_cases = 2 if need_g1_fem else 1
    off_udl = n_dead_cases
    off_pnode = off_udl + total_el
    off_pint = off_pnode + n_free_nodes
    n_cases = off_pint + n_int_cases

    f_batch = np.zeros((ndof, n_cases), dtype=float)

    # Unit UDL equivalent nodal load vector per element: [-L/2, -L^2/12, -L/2, +L^2/12]
    unit_fe_udl = np.stack(
        [
            -0.5 * el_lengths,
            -(el_lengths * el_lengths) / 12.0,
            -0.5 * el_lengths,
            (el_lengths * el_lengths) / 12.0,
        ],
        axis=1,
    )  # (total_el, 4)

    # Dead load cases (g2 and optionally full_continuous g1)
    fe_g2 = g2 * unit_fe_udl
    np.add.at(f_batch[:, 0], el_dofs, fe_g2)
    if need_g1_fem:
        fe_g1 = g1 * unit_fe_udl
        np.add.at(f_batch[:, 1], el_dofs, fe_g1)

    # Element-by-element unit UDL cases [off_udl : off_pnode]
    el_idx_arr = np.arange(total_el, dtype=int)
    udl_case_ids = off_udl + el_idx_arr
    f_batch[el_dofs, udl_case_ids[:, None]] = unit_fe_udl

    # Nodal unit downward concentrated load cases [off_pnode : off_pint]
    if n_free_nodes > 0:
        pnode_case_ids = off_pnode + np.arange(n_free_nodes, dtype=int)
        f_batch[2 * free_load_nodes, pnode_case_ids] = -1.0

    # Intra-element unit downward concentrated load cases [off_pint : n_cases]
    int_fracs = sub_fracs[1:n_sub_pts]  # (7,)
    a_xi_mat = el_lengths[:, None] * int_fracs[None, :]  # (total_el, 7)
    L_mat = el_lengths[:, None]
    b_xi_mat = L_mat - a_xi_mat
    fe_pt_mat = np.stack(
        [
            -(b_xi_mat * b_xi_mat * (3.0 * a_xi_mat + b_xi_mat)) / (L_mat**3),
            -(a_xi_mat * b_xi_mat * b_xi_mat) / (L_mat * L_mat),
            -(a_xi_mat * a_xi_mat * (a_xi_mat + 3.0 * b_xi_mat)) / (L_mat**3),
            (a_xi_mat * a_xi_mat * b_xi_mat) / (L_mat * L_mat),
        ],
        axis=-1,
    )  # (total_el, 7, 4)
    fe_pt_flat = fe_pt_mat.reshape(n_int_cases, 4)
    int_el_ids = np.repeat(el_idx_arr, n_int_sub)
    pint_case_ids = off_pint + np.arange(n_int_cases, dtype=int)
    f_batch[el_dofs[int_el_ids], pint_case_ids[:, None]] = fe_pt_flat

    # Save the applied support loads before reusing the RHS for displacements.
    reactions_batch = -f_batch[sup_dofs, :].T
    f_batch[sup_dofs] = 0.0
    u_batch = _solve_beam_load_cases(k_global, f_batch)

    # Each restrained node only receives forces from its two neighboring elements.
    for idx, dof in enumerate(sup_dofs):
        local = slice(max(0, dof - 3), dof + 4)
        reactions_batch[:, idx] += np.einsum("i,ij->j", k_support[idx, local], u_batch[local])

    # Each moving load has fixed-end forces only in its own element. Subtract
    # those sparse contributions directly instead of allocating a second tensor.
    ue_batch = np.lib.stride_tricks.sliding_window_view(u_batch, 4, axis=0)[::2].transpose(0, 2, 1)
    fe_true_batch = np.einsum("eab,ebc->cea", ke_stack, ue_batch)
    fe_true_batch[0] -= fe_g2
    if need_g1_fem:
        fe_true_batch[1] -= fe_g1
    fe_true_batch[udl_case_ids, el_idx_arr] -= unit_fe_udl
    fe_true_batch[pint_case_ids, int_el_ids] -= fe_pt_flat
    # Convert from element sign convention in place. Keep cases contiguous
    # so extrema over load cases below need no strided gather.
    fe_true_batch[:, :, 1:3] *= -1.0
    v_left_batch, m_left_batch, v_right_batch, m_right_batch = fe_true_batch.transpose(2, 0, 1)
    m_nodes_batch = np.empty((n_cases, n_nodes), dtype=float, order="F")
    m_nodes_batch[:, 0] = m_left_batch[:, 0]
    if total_el > 1:
        interior = m_nodes_batch[:, 1:total_el]
        np.add(m_right_batch[:, :-1], m_left_batch[:, 1:], out=interior)
        interior *= 0.5
    m_nodes_batch[:, total_el] = m_right_batch[:, -1]

    # Stage 1 & Stage 2 dead loads
    m_g2 = m_nodes_batch[0]
    m_left_g2 = m_left_batch[0]
    m_right_g2 = m_right_batch[0]
    v_left_g2 = v_left_batch[0]
    v_right_g2 = v_right_batch[0]
    r_g2 = reactions_batch[0]

    if not need_g1_fem:
        m_g1 = np.zeros(n_nodes, dtype=float)
        m_left_g1 = np.zeros(total_el, dtype=float)
        m_right_g1 = np.zeros(total_el, dtype=float)
        v_left_g1 = np.zeros(total_el, dtype=float)
        v_right_g1 = np.zeros(total_el, dtype=float)
        r_g1 = np.zeros(len(support_nodes), dtype=float)
        for s_idx, sp in enumerate(spans):
            x0 = xs[s_idx * ne_span]
            for e in range(s_idx * ne_span, (s_idx + 1) * ne_span):
                xi_l = xs[e] - x0
                xi_r = xs[e + 1] - x0
                m_left_g1[e] = 0.5 * g1 * xi_l * (sp - xi_l)
                m_right_g1[e] = 0.5 * g1 * xi_r * (sp - xi_r)
                v_left_g1[e] = g1 * (0.5 * sp - xi_l)
                v_right_g1[e] = g1 * (0.5 * sp - xi_r)
            for i in range(s_idx * ne_span, (s_idx + 1) * ne_span + 1):
                xi = xs[i] - x0
                m_g1[i] = 0.5 * g1 * xi * (sp - xi)
            r_g1[s_idx] += 0.5 * g1 * sp
            r_g1[s_idx + 1] += 0.5 * g1 * sp
    else:
        m_g1 = m_nodes_batch[1]
        m_left_g1 = m_left_batch[1]
        m_right_g1 = m_right_batch[1]
        v_left_g1 = v_left_batch[1]
        v_right_g1 = v_right_batch[1]
        r_g1 = reactions_batch[1]

    m_dead = m_g1 + m_g2
    m_left_dead = m_left_g1 + m_left_g2
    m_right_dead = m_right_g1 + m_right_g2
    v_left_dead = v_left_g1 + v_left_g2
    v_right_dead = v_right_g1 + v_right_g2
    v_dead = _nodal_max_abs_shear(v_left_dead, v_right_dead)
    r_dead = r_g1 + r_g2
    total_dead_load_kn = (g1 + g2) * sum(spans)
    max_moment_jump_dead = float(np.max(np.abs(m_right_dead[:-1] - m_left_dead[1:]))) if total_el > 1 else 0.0

    # JTG D60-2015 §4.3.2: continuous beam fundamental frequency f_1 includes g1 + g2 dead mass and continuous mode coeff!
    l_max = max(spans)
    grade_scale = 1.0 if str(load_grade).lower() != "highway-ii" else 0.75
    qk = 10.5 * grade_scale
    pk = (270.0 if l_max <= 5.0 else min(360.0, 270.0 + 2.0 * (l_max - 5.0))) * grade_scale
    mass_per_m_kg = max(((g1 + max(0.0, g2)) * 1000.0) / 9.81, 1.0)
    mode_coeff = (13.616 / (2.0 * math.pi)) if n_spans >= 2 else (0.5 * math.pi)
    freq_hz = (mode_coeff / (l_max * l_max)) * math.sqrt((ei * 1000.0) / mass_per_m_kg)
    mu = 0.05 if freq_hz < 1.5 else (0.45 if freq_hz > 14.0 else 0.1767 * math.log(freq_hz) - 0.0157)
    live_scale_m = (1.0 + mu) * m_cq
    live_scale_v = (1.0 + mu) * m_oq

    m_dead_grid = (
        m_left_dead[:, None]
        + v_left_dead[:, None] * el_xi_grid
        - 0.5 * (g1 + g2) * (el_xi_grid**2)
    )

    # 1. Unit downward UDL response per element & per span (vectorized slice!)
    sl_udl = slice(off_udl, off_pnode)
    el_unit_m = m_nodes_batch[sl_udl]
    el_unit_ml = m_left_batch[sl_udl]
    el_unit_vl = v_left_batch[sl_udl]
    el_unit_vr = v_right_batch[sl_udl]
    el_unit_r = reactions_batch[sl_udl]
    el_unit_m_grid = el_unit_vl[:, :, None] * el_xi_grid[None, :, :]
    el_unit_m_grid += el_unit_ml[:, :, None]
    el_unit_m_grid[el_idx_arr, el_idx_arr, :] -= 0.5 * (el_xi_grid**2)

    # Explicit multi-span pattern set (single-span, adjacent two-span, alternating odd/even, all-span, and subsets)
    pattern_set: set[tuple[int, ...]] = set()
    for s in range(n_spans):
        pattern_set.add((s,))
    for s in range(n_spans - 1):
        pattern_set.add((s, s + 1))
    even_pat = tuple(range(0, n_spans, 2))
    odd_pat = tuple(range(1, n_spans, 2))
    if even_pat:
        pattern_set.add(even_pat)
    if odd_pat:
        pattern_set.add(odd_pat)
    pattern_set.add(tuple(range(n_spans)))
    if n_spans <= 6:
        for k_cnt in range(1, n_spans + 1):
            for comb in combinations(range(n_spans), k_cnt):
                pattern_set.add(comb)

    m_udl_max = qk * np.sum(np.maximum(el_unit_m, 0.0), axis=0)
    m_udl_min = qk * np.sum(np.minimum(el_unit_m, 0.0), axis=0)
    np.maximum(el_unit_m_grid, 0.0, out=el_unit_m_grid)
    m_udl_max_grid = qk * np.sum(el_unit_m_grid, axis=0)
    r_udl_max = qk * np.sum(np.maximum(el_unit_r, 0.0), axis=0)
    r_udl_min = qk * np.sum(np.minimum(el_unit_r, 0.0), axis=0)

    vl_udl_max = qk * np.sum(np.maximum(el_unit_vl, 0.0), axis=0)
    vl_udl_min = qk * np.sum(np.minimum(el_unit_vl, 0.0), axis=0)
    vr_udl_max = qk * np.sum(np.maximum(el_unit_vr, 0.0), axis=0)
    vr_udl_min = qk * np.sum(np.minimum(el_unit_vr, 0.0), axis=0)

    # 2. Moving concentrated load Pk across all non-support nodes AND 7 interior stations per element (vectorized!)
    pk_vl_max = np.zeros(total_el, dtype=float)
    pk_vr_min = np.zeros(total_el, dtype=float)
    pk_r_max = np.zeros(len(support_nodes), dtype=float)
    for idx_sup, sn in enumerate(support_nodes):
        pk_r_max[idx_sup] = max(pk_r_max[idx_sup], 1.0)
        if sn < total_el:
            pk_vl_max[sn] = max(pk_vl_max[sn], 1.0)
        if sn > 0:
            pk_vr_min[sn - 1] = min(pk_vr_min[sn - 1], -1.0)

    sl_pk_all = slice(off_pnode, n_cases)
    pk_m_max = np.maximum(0.0, np.max(m_nodes_batch[sl_pk_all], axis=0))
    pk_m_min = np.minimum(0.0, np.min(m_nodes_batch[sl_pk_all], axis=0))
    pk_vl_max = np.maximum(pk_vl_max, np.max(v_left_batch[sl_pk_all], axis=0))
    pk_vl_min = np.minimum(0.0, np.min(v_left_batch[sl_pk_all], axis=0))
    pk_vr_max = np.maximum(0.0, np.max(v_right_batch[sl_pk_all], axis=0))
    pk_vr_min = np.minimum(pk_vr_min, np.min(v_right_batch[sl_pk_all], axis=0))
    pk_r_max = np.maximum(pk_r_max, np.max(reactions_batch[sl_pk_all], axis=0))
    pk_r_min = np.minimum(0.0, np.min(reactions_batch[sl_pk_all], axis=0))

    # Stream the same nine stations through one scratch matrix. A point load
    # changes the moment slope only to the right of its own location.
    pk_m_max_grid = np.empty_like(el_xi_grid)
    moments = np.empty_like(v_left_batch[sl_pk_all])
    a_xi_flat = a_xi_mat.reshape(n_int_cases)
    local_cases = (pint_case_ids - off_pnode, int_el_ids)
    for j, xi in enumerate(el_xi_grid.T):
        np.multiply(v_left_batch[sl_pk_all], xi, out=moments)
        moments += m_left_batch[sl_pk_all]
        moments[local_cases] -= np.maximum(0.0, xi[int_el_ids] - a_xi_flat)
        pk_m_max_grid[:, j] = np.maximum(0.0, np.max(moments, axis=0))

    # Combine lane UDL + concentrated Pk (JTG D60-2015 §4.3.1: 1.2 * Pk for shear)
    m_live_pos = live_scale_m * (m_udl_max + pk * pk_m_max)
    m_live_neg = live_scale_m * (m_udl_min + pk * pk_m_min)
    m_live_pos_grid = live_scale_m * (m_udl_max_grid + pk * pk_m_max_grid)
    # Enforce exact zero moment at end simple supports against floating-point roundoff (~1e-13)
    m_live_pos[0] = 0.0
    m_live_pos[-1] = 0.0
    m_live_neg[0] = 0.0
    m_live_neg[-1] = 0.0
    m_live_pos_grid[0, 0] = 0.0
    m_live_pos_grid[-1, -1] = 0.0

    vl_live_pos = live_scale_v * (vl_udl_max + 1.2 * pk * pk_vl_max)
    vl_live_neg = live_scale_v * (vl_udl_min + 1.2 * pk * pk_vl_min)
    vr_live_pos = live_scale_v * (vr_udl_max + 1.2 * pk * pk_vr_max)
    vr_live_neg = live_scale_v * (vr_udl_min + 1.2 * pk * pk_vr_min)

    v_live_el_left = np.maximum(np.abs(vl_live_pos), np.abs(vl_live_neg))
    v_live_el_right = np.maximum(np.abs(vr_live_pos), np.abs(vr_live_neg))
    v_live_max = _nodal_max_abs_shear(v_live_el_left, v_live_el_right)

    r_live_max = live_scale_v * (r_udl_max + 1.2 * pk * pk_r_max)
    r_live_min = live_scale_v * (r_udl_min + 1.2 * pk * pk_r_min)

    # JTG D60-2015 Table 4.1.6: gamma_G = 1.2 when permanent action is unfavorable, 1.0 when favorable!
    gamma_g_sag = np.where(m_dead >= 0.0, 1.2, 1.0)
    gamma_g_sag_grid = np.where(m_dead_grid >= 0.0, 1.2, 1.0)
    gamma_g_hog = np.where(m_dead <= 0.0, 1.2, 1.0)
    m_uls_sag = safety_factor_gamma0 * (gamma_g_sag * m_dead + 1.4 * m_live_pos)
    m_uls_sag_grid = safety_factor_gamma0 * (gamma_g_sag_grid * m_dead_grid + 1.4 * m_live_pos_grid)
    m_uls_hog = safety_factor_gamma0 * (gamma_g_hog * m_dead + 1.4 * m_live_neg)
    m_sls_sag = m_dead + 0.7 * m_live_pos
    m_sls_sag_grid = m_dead_grid + 0.7 * m_live_pos_grid
    m_sls_hog = m_dead + 0.7 * m_live_neg

    v_uls_left_el = safety_factor_gamma0 * np.maximum(
        np.abs(np.where(v_left_dead >= 0.0, 1.2, 1.0) * v_left_dead + 1.4 * vl_live_pos),
        np.abs(np.where(v_left_dead <= 0.0, 1.2, 1.0) * v_left_dead + 1.4 * vl_live_neg),
    )
    v_uls_right_el = safety_factor_gamma0 * np.maximum(
        np.abs(np.where(v_right_dead >= 0.0, 1.2, 1.0) * v_right_dead + 1.4 * vr_live_pos),
        np.abs(np.where(v_right_dead <= 0.0, 1.2, 1.0) * v_right_dead + 1.4 * vr_live_neg),
    )
    v_uls = _nodal_max_abs_shear(v_uls_left_el, v_uls_right_el)
    r_uls = safety_factor_gamma0 * (np.where(r_dead >= 0.0, 1.2, 1.0) * r_dead + 1.4 * r_live_max)
    # JTG D60-2015 Table 4.1.6: favorable dead reaction uses gamma_G = 1.0 against upward live uplift (`r_live_min < 0`)
    r_uls_min = safety_factor_gamma0 * (np.minimum(1.0 * r_dead, 1.2 * r_dead) + 1.4 * r_live_min)

    span_summaries = []
    for s_idx, sp in enumerate(spans):
        sl_nodes = slice(s_idx * ne_span, (s_idx + 1) * ne_span + 1)
        sl_els = slice(s_idx * ne_span, (s_idx + 1) * ne_span)
        exact_dead_sag = _exact_span_sagging_peak(
            s_idx, m_left_dead, m_right_dead, v_left_dead, g1 + g2
        )
        dead_sag_factor = 1.2 if exact_dead_sag >= 0.0 else 1.0
        nodal_uls_sag = float(np.max(m_uls_sag[sl_nodes]))
        if live_scale_m == 0.0:
            exact_uls_sag = safety_factor_gamma0 * dead_sag_factor * exact_dead_sag
            exact_sls_sag = exact_dead_sag
        else:
            exact_uls_sag = max(
                nodal_uls_sag,
                float(np.max(m_uls_sag_grid[sl_els])),
                safety_factor_gamma0 * dead_sag_factor * exact_dead_sag,
            )
            exact_sls_sag = max(
                float(np.max(m_sls_sag[sl_nodes])),
                float(np.max(m_sls_sag_grid[sl_els])),
                exact_dead_sag,
            )
        span_v_uls = max(float(np.max(v_uls_left_el[sl_els])), float(np.max(v_uls_right_el[sl_els])))
        span_summaries.append(
            {
                "span_no": s_idx + 1,
                "span_m": round(sp, 3),
                "max_sagging_dead_knm": round(exact_dead_sag, 6),
                "min_hogging_dead_knm": round(float(np.min(m_dead[sl_nodes])), 6),
                "max_sagging_uls_knm": round(exact_uls_sag, 4),
                "min_hogging_uls_knm": round(float(np.min(m_uls_hog[sl_nodes])), 4),
                "max_sagging_sls_knm": round(exact_sls_sag, 4),
                "min_hogging_sls_knm": round(float(np.min(m_sls_hog[sl_nodes])), 4),
                "max_shear_uls_kn": round(span_v_uls, 4),
            }
        )

    support_envelopes = []
    for idx, sn in enumerate(support_nodes):
        m_left_pier = float(m_right_dead[sn - 1]) if sn > 0 else float(m_left_dead[0])
        m_right_pier = float(m_left_dead[sn]) if sn < total_el else float(m_right_dead[total_el - 1])
        r_min_val = float(r_uls_min[idx])
        support_envelopes.append(
            {
                "support_index": idx,
                "station_x_m": round(xs[sn], 4),
                "moment_dead_knm": round(float(m_dead[sn]), 6),
                "moment_g1_knm": round(float(m_g1[sn]), 6),
                "moment_g2_knm": round(float(m_g2[sn]), 6),
                "moment_left_dead_knm": round(m_left_pier, 6),
                "moment_right_dead_knm": round(m_right_pier, 6),
                "hogging_moment_uls_knm": round(float(m_uls_hog[sn]), 4),
                "hogging_moment_sls_knm": round(float(m_sls_hog[sn]), 4),
                "reaction_g1_kn": round(float(r_g1[idx]), 6),
                "reaction_g2_kn": round(float(r_g2[idx]), 6),
                "reaction_dead_kn": round(float(r_dead[idx]), 6),
                "reaction_live_max_kn": round(float(r_live_max[idx]), 6),
                "reaction_live_min_kn": round(float(r_live_min[idx]), 6),
                "reaction_uls_kn": round(float(r_uls[idx]), 4),
                "reaction_uls_min_kn": round(r_min_val, 4),
                "uplift_risk": bool(r_min_val < -1e-6),
            }
        )

    return {
        "structural_system": "continuous_beam",
        "construction_method": construction_method,
        "spans_m": [round(s, 3) for s in spans],
        "total_length_m": round(sum(spans), 3),
        "elements_per_span": ne_span,
        "g1_dead_kn_m": round(g1, 6),
        "g2_dead_kn_m": round(g2, 6),
        "total_dead_load_kn": round(total_dead_load_kn, 6),
        "dead_reaction_sum_kn": round(float(np.sum(r_dead)), 6),
        "dead_reaction_equilibrium_error_kn": round(abs(float(np.sum(r_dead)) - total_dead_load_kn), 10),
        "max_nodal_moment_discontinuity_knm": round(max_moment_jump_dead, 10),
        "live_pattern_count": len(pattern_set),
        "fundamental_freq_hz": round(freq_hz, 4),
        "impact_factor_mu": round(mu, 4),
        "load_grade": str(load_grade),
        "safety_factor_gamma0": round(float(safety_factor_gamma0), 4),
        "max_sagging_uls_knm": round(max(s["max_sagging_uls_knm"] for s in span_summaries), 4),
        "max_hogging_uls_knm": round(float(np.min(m_uls_hog)), 4),
        "max_shear_uls_kn": round(float(np.max(v_uls)), 4),
        "uplift_risk": bool(any(s["uplift_risk"] for s in support_envelopes)),
        "span_summaries": span_summaries,
        "support_envelopes": support_envelopes,
        "stations_x_m": [round(x, 6) for x in xs],
        "m_g1_knm": [round(float(v), 8) for v in m_g1],
        "m_g2_knm": [round(float(v), 8) for v in m_g2],
        "m_dead_knm": [round(float(v), 8) for v in m_dead],
        "v_dead_max_kn": [round(float(v), 6) for v in v_dead],
        "reactions_g1_kn": [round(float(v), 8) for v in r_g1],
        "reactions_g2_kn": [round(float(v), 8) for v in r_g2],
        "reactions_dead_kn": [round(float(v), 8) for v in r_dead],
        "reactions_live_max_kn": [round(float(v), 6) for v in r_live_max],
        "reactions_uls_kn": [round(float(v), 6) for v in r_uls],
        "reactions_uls_min_kn": [round(float(v), 6) for v in r_uls_min],
        "m_live_max_kNm": [round(float(v), 6) for v in m_live_pos],
        "m_live_min_kNm": [round(float(v), 6) for v in m_live_neg],
        "v_live_max_kN": [round(float(v), 6) for v in v_live_max],
        "envelope_m_uls_sag_knm": [round(float(v), 6) for v in m_uls_sag],
        "envelope_m_uls_hog_knm": [round(float(v), 6) for v in m_uls_hog],
        "envelope_v_uls_kn": [round(float(v), 6) for v in v_uls],
    }


def compute_curved_skew_bridge_layout(
    *,
    spans_m: Sequence[float] = (30.0, 30.0, 30.0),
    curve_radius_m: float | None = 280.0,
    skew_angle_deg: float = 15.0,
    n_girders: int = 4,
    girder_spacing_m: float = 2.90,
    design_speed_kmh: float = 80.0,
    start_station_m: float = 1000.0,
) -> dict[str, Any]:
    """Compute curved/skewed bridge stakeout coordinates, concentric girder chord/arc lengths, and amplification factors.

    Coordinate convention:
    - At `start_station_m`, bridge centerline starts at `(0, 0)` with tangent along `+x` (`azimuth = 0 deg`).
    - For `curve_radius_m = R != None`, the horizontal circular curve has center at `(0, R)`:
      `pier_axis_rad = theta + pi/2 + skew_rad` points toward `(0, +R)` for `off > 0` (so `R > 0` places `off > 0`
      on the inner arc of radius `R - off`, and `off < 0` on the outer arc of radius `R - off`).
    - Along each skewed pier axis, bearing positions solve the exact ray-circle intersection with concentric girder
      radius `|R - off|`, guaranteeing exact Euclidean chord / circular arc geometric consistency across spans.
    """
    if not (0.0 <= abs(skew_angle_deg) <= 60.0):
        raise ValueError(f"skew_angle_deg must be within [-60, 60], got {skew_angle_deg}")
    if n_girders < 1 or girder_spacing_m <= 0.0:
        raise ValueError("n_girders must be >= 1 and girder_spacing_m > 0")
    spans = [float(s) for s in spans_m]
    if not spans or any(s <= 0.0 for s in spans):
        raise ValueError(f"spans_m must contain positive span lengths, got {spans}")

    skew_rad = math.radians(skew_angle_deg)
    cos_skew = math.cos(skew_rad)
    sin_skew = math.sin(skew_rad)
    offsets = [(i - 0.5 * (n_girders - 1)) * girder_spacing_m for i in range(n_girders)]

    is_curved = curve_radius_m is not None and abs(curve_radius_m) > 1e-3 and abs(curve_radius_m) < 1e6
    r_val = float(curve_radius_m) if is_curved and curve_radius_m is not None else None
    if r_val is not None and any(abs(r_val - off) <= 1.0 for off in offsets):
        raise ValueError("curve_radius_m magnitude must exceed maximum transverse girder offset")

    centrifugal_coeff = (
        min(0.50, (design_speed_kmh**2) / (127.0 * abs(r_val)))
        if r_val is not None
        else 0.0
    )
    superelevation_pct = min(6.0, round(centrifugal_coeff * 28.0, 2)) if r_val is not None else 2.0

    support_stations: list[float] = [start_station_m]
    for s in spans:
        support_stations.append(support_stations[-1] + s)

    def _dist_along_skew_axis(off: float) -> float:
        if r_val is None:
            return off / max(cos_skew, 0.25)
        # Exact intersection of skewed pier ray from centerline (radius R) with concentric girder circle |R - off|:
        # (R - d*cos(alpha))^2 + (d*sin(alpha))^2 = (R - off)^2  =>  d = off*(2 - off/R) / (cos(alpha) + sqrt((1 - off/R)^2 - sin^2(alpha)))
        u_ratio = off / r_val
        disc = (1.0 - u_ratio) ** 2 - sin_skew * sin_skew
        if disc <= 1e-12:
            return off / max(cos_skew, 0.25)
        return (off * (2.0 - u_ratio)) / (cos_skew + math.sqrt(disc))

    pier_stakeout: list[dict[str, Any]] = []
    raw_bearing_xy: list[list[tuple[float, float]]] = []
    for sup_i, st in enumerate(support_stations):
        arc_s = st - start_station_m
        if r_val is not None:
            theta = arc_s / r_val
            cx = r_val * math.sin(theta)
            cy = r_val * (1.0 - math.cos(theta))
            tangent_az_deg = math.degrees(theta)
        else:
            theta = 0.0
            cx, cy = arc_s, 0.0
            tangent_az_deg = 0.0

        # Pier axis normal is 90 deg + skew_angle_deg relative to centerline tangent
        pier_axis_rad = theta + 0.5 * math.pi + skew_rad
        bearings = []
        pier_xy_row: list[tuple[float, float]] = []
        for g_idx, off in enumerate(offsets):
            dist_along_skew = _dist_along_skew_axis(off)
            bx = cx + dist_along_skew * math.cos(pier_axis_rad)
            by = cy + dist_along_skew * math.sin(pier_axis_rad)
            pier_xy_row.append((bx, by))
            r_girder = abs(r_val - off) if r_val is not None else None
            side_tag = (
                "centerline"
                if r_val is None or abs(off) < 1e-9
                else ("inner" if abs(r_val - off) < abs(r_val) else "outer")
            )
            bearings.append(
                {
                    "girder_no": g_idx + 1,
                    "transverse_offset_m": round(off, 6),
                    "skew_axis_offset_m": round(dist_along_skew, 6),
                    "curve_side": side_tag,
                    "radius_m": round(r_girder, 6) if r_girder is not None else None,
                    "x_m": round(bx, 6),
                    "y_m": round(by, 6),
                }
            )
        raw_bearing_xy.append(pier_xy_row)
        pier_stakeout.append(
            {
                "support_no": sup_i,
                "station_m": round(st, 4),
                "center_x_m": round(cx, 6),
                "center_y_m": round(cy, 6),
                "tangent_azimuth_deg": round(tangent_az_deg, 4),
                "pier_axis_azimuth_deg": round(math.degrees(pier_axis_rad), 4),
                "bearings": bearings,
            }
        )

    girder_arc_lengths: list[dict[str, Any]] = []
    girder_arc_lengths_m: list[list[float]] = []
    girder_chord_lengths_m: list[list[float]] = []
    for s_idx, sp in enumerate(spans):
        theta_span = (sp / r_val) if r_val is not None else 0.0
        lengths = []
        span_arcs_row: list[float] = []
        span_chords_row: list[float] = []
        for g_idx, off in enumerate(offsets):
            bx0, by0 = raw_bearing_xy[s_idx][g_idx]
            bx1, by1 = raw_bearing_xy[s_idx + 1][g_idx]
            chord_len = math.hypot(bx1 - bx0, by1 - by0)
            if r_val is not None:
                r_g = abs(r_val - off)
                arc_len = sp * (1.0 - off / r_val)
                # Geometric arc reconstructed directly from bearing Euclidean chord on radius r_g
                sin_half = min(1.0, max(-1.0, chord_len / (2.0 * r_g)))
                arc_from_chord = 2.0 * r_g * math.asin(sin_half)
            else:
                r_g = None
                arc_len = sp
                arc_from_chord = chord_len
            span_arcs_row.append(round(arc_len, 6))
            span_chords_row.append(round(chord_len, 6))
            lengths.append(
                {
                    "girder_no": g_idx + 1,
                    "transverse_offset_m": round(off, 6),
                    "radius_m": round(r_g, 6) if r_g is not None else None,
                    "arc_length_m": round(arc_len, 6),
                    "chord_length_m": round(chord_len, 6),
                    "arc_from_bearing_chord_m": round(arc_from_chord, 6),
                    "delta_mm": round((arc_len - sp) * 1000.0, 3),
                }
            )
        girder_arc_lengths_m.append(span_arcs_row)
        girder_chord_lengths_m.append(span_chords_row)
        girder_arc_lengths.append(
            {
                "span_no": s_idx + 1,
                "centerline_span_m": round(sp, 4),
                "central_angle_deg": round(math.degrees(theta_span), 4),
                "girders": lengths,
            }
        )

    # Skew bending reduction & obtuse-corner reaction/torsion amplification
    cos_a = math.cos(skew_rad)
    sin_a = abs(math.sin(skew_rad))
    skew_moment_factor = round(1.0 - 0.18 * (sin_a**2), 4)
    obtuse_shear_amplification = round(1.0 + 0.42 * sin_a / max(cos_a, 0.5), 4)
    curved_torsion_amplification = round(1.0 + (sum(spans) / len(spans)) / (3.2 * abs(r_val)), 4) if r_val is not None else 1.0

    return {
        "is_curved": is_curved,
        "curve_radius_m": r_val,
        "circle_center_xy_m": [0.0, round(r_val, 6)] if r_val is not None else None,
        "skew_angle_deg": round(skew_angle_deg, 2),
        "centrifugal_coeff": round(centrifugal_coeff, 4),
        "recommended_superelevation_pct": superelevation_pct,
        "skew_moment_factor": skew_moment_factor,
        "obtuse_shear_amplification": obtuse_shear_amplification,
        "curved_torsion_amplification": curved_torsion_amplification,
        "pier_stakeout": pier_stakeout,
        "girder_arc_lengths": girder_arc_lengths,
        "girder_arc_lengths_m": girder_arc_lengths_m,
        "girder_chord_lengths_m": girder_chord_lengths_m,
    }


def check_bridge_seismic_e1_e2(
    *,
    pier_clear_height_m: float = 9.0,
    column_diameter_m: float = 1.4,
    n_columns: int = 2,
    tributary_superstructure_weight_kn: float = 6800.0,
    concrete_fc_mpa: float = 13.8,
    concrete_ec_mpa: float = 30000.0,
    rebar_fy_mpa: float = 400.0,
    longitudinal_rebar_ratio: float = 0.014,
    stirrup_volumetric_ratio: float = 0.009,
    pga_e1_g: float = 0.10,
    pga_e2_g: float = 0.22,
    site_tg_s: float = 0.40,
    importance_ci_e1: float = 1.0,
    importance_ci_e2: float = 1.7,
    max_axial_load_ratio: float = 0.30,
) -> dict[str, Any]:
    """Perform JTG/T 2231-01-2020 E1 elastic & E2 plastic-hinge ductility/capacity-shear checks."""
    if isinstance(n_columns, bool) or int(n_columns) != n_columns or int(n_columns) < 1:
        raise ValueError(f"n_columns must be an integer >= 1, got {n_columns!r}")
    n_columns = int(n_columns)
    if pier_clear_height_m <= 0.0 or column_diameter_m <= 0.0 or concrete_fc_mpa <= 0.0 or concrete_ec_mpa <= 0.0:
        raise ValueError("pier_clear_height_m, column_diameter_m, concrete_fc_mpa, and concrete_ec_mpa must be > 0")

    r_col = 0.5 * column_diameter_m
    area_col = math.pi * r_col * r_col
    i_col = 0.25 * math.pi * (r_col**4)
    i_cracked = 0.55 * i_col  # effective cracked stiffness per JTG/T 2231-01-2020
    ec_kn_m2 = concrete_ec_mpa * 1000.0

    # Longitudinal cantilever stiffness per pier (fixed base, free/pinned bearing top)
    k_pier_kn_m = n_columns * (3.0 * ec_kn_m2 * i_cracked) / max(pier_clear_height_m**3, 0.1)
    pier_self_wt_kn = n_columns * area_col * pier_clear_height_m * 25.0
    eff_weight_kn = max(0.0, tributary_superstructure_weight_kn) + 0.35 * pier_self_wt_kn
    mass_ton = max(1e-3, eff_weight_kn / 9.81)
    t1_s = 2.0 * math.pi * math.sqrt(mass_ton / max(k_pier_kn_m, 1.0))

    def _spectrum_sa_g(pga_g: float, ci: float, period_s: float) -> float:
        s_max = 2.5 * ci * pga_g
        if period_s < 0.1:
            return s_max * (0.4 + 6.0 * period_s)
        if period_s <= site_tg_s:
            return s_max
        return s_max * ((site_tg_s / period_s) ** 0.9)

    sa_e1_g = _spectrum_sa_g(pga_e1_g, importance_ci_e1, t1_s)
    sa_e2_g = _spectrum_sa_g(pga_e2_g, importance_ci_e2, t1_s)

    v_e1_kn = eff_weight_kn * sa_e1_g
    m_e1_per_col_knm = (v_e1_kn / n_columns) * pier_clear_height_m
    disp_e1_mm = (v_e1_kn / k_pier_kn_m) * 1000.0

    # Axial compression ratio & P-M interaction yield/plastic moment capacity per circular RC column
    n_per_col_kn = max(0.0, tributary_superstructure_weight_kn + pier_self_wt_kn) / n_columns
    as_total_m2 = longitudinal_rebar_ratio * area_col
    n_fc_area_kn = concrete_fc_mpa * 1000.0 * area_col
    axial_ratio = n_per_col_kn / max(1.0, n_fc_area_kn)
    axial_ratio_passed = axial_ratio <= max_axial_load_ratio + 1e-9

    m_y0_knm = 0.38 * as_total_m2 * rebar_fy_mpa * 1000.0 * column_diameter_m
    eta_bal = 0.35
    n_bal_kn = eta_bal * n_fc_area_kn
    m_y_bal_knm = m_y0_knm + 0.12 * n_bal_kn * column_diameter_m * 0.75
    eta_crush = 0.85 + (as_total_m2 * rebar_fy_mpa * 1000.0) / max(1.0, n_fc_area_kn)

    if axial_ratio <= eta_bal:
        m_yield_knm = m_y0_knm + 0.12 * n_per_col_kn * column_diameter_m * (1.0 - 0.25 * (axial_ratio / eta_bal))
    elif axial_ratio < eta_crush:
        # Smooth C0-continuous compression-controlled P-M branch from eta_bal down to pure axial crushing eta_crush
        t_crush = max(0.0, (eta_crush - axial_ratio) / max(0.1, eta_crush - eta_bal))
        m_yield_knm = m_y_bal_knm * (t_crush ** 1.25)
    else:
        m_yield_knm = 0.0

    m_plastic_knm = 1.18 * m_yield_knm
    e1_passed = axial_ratio_passed and (m_yield_knm > 1e-3) and (m_e1_per_col_knm <= m_yield_knm)

    # E2 equal-displacement / R-mu-T inelastic displacement demand & plastic hinge ductility
    v_e2_elastic_kn = eff_weight_kn * sa_e2_g
    disp_e2_demand_mm = (
        (v_e2_elastic_kn / k_pier_kn_m) * 1000.0
        if t1_s >= 1.25 * site_tg_s
        else (v_e2_elastic_kn / k_pier_kn_m) * 1000.0 * (1.0 + 0.25 * (1.25 * site_tg_s - t1_s) / site_tg_s)
    )
    disp_yield_mm = max(0.1, ((m_yield_knm * n_columns / pier_clear_height_m) / k_pier_kn_m) * 1000.0)
    mu_demand = disp_e2_demand_mm / max(disp_yield_mm, 0.1)

    # Plastic hinge length Lp & consistent kinematic curvature-to-displacement ductility (monotonically decreasing with eta)
    lp_m = max(0.08 * pier_clear_height_m + 0.022 * rebar_fy_mpa * 0.028, 0.044 * rebar_fy_mpa * 0.028, 0.40)
    eps_cu_base = 0.004 + 1.4 * stirrup_volumetric_ratio * rebar_fy_mpa * 0.09 / max(1.3 * concrete_fc_mpa, 5.0)
    high_axial_decay = max(0.0, 1.0 - 0.85 * max(0.0, axial_ratio - eta_bal) / max(0.20, 1.0 - eta_bal))
    eps_cu = eps_cu_base * high_axial_decay
    phi_y = 2.25 * (rebar_fy_mpa / 200000.0) / column_diameter_m
    c_depth_ratio = min(0.95, max(0.24, 0.20 + 0.75 * axial_ratio))
    phi_u = eps_cu / (c_depth_ratio * column_diameter_m)
    lp_ratio = min(0.50, lp_m / max(pier_clear_height_m, 0.50))
    kinematic_dp_over_dy = 3.0 * max(0.0, (phi_u / max(phi_y, 1e-6)) - 1.0) * lp_ratio * (1.0 - 0.5 * lp_ratio)
    allowable_mu = max(1.0, 1.0 + kinematic_dp_over_dy / 1.8)
    disp_u_mm = disp_yield_mm * (1.0 + 1.8 * (allowable_mu - 1.0))

    # Capacity-protected shear check Vu0 >= 1.20 * V_plastic (JTG/T 2231-01-2020 §7.4.3 — single 1.20 overstrength factor!)
    v_plastic_col_kn = m_plastic_knm / pier_clear_height_m
    d_core_m = max(0.60 * column_diameter_m, column_diameter_m - 0.12)
    area_core = 0.25 * math.pi * d_core_m * d_core_m
    vc_factor = max(0.0, min(1.0, (0.85 - axial_ratio) / 0.15))
    v_c_kn = 0.85 * vc_factor * 0.10 * concrete_fc_mpa * 1000.0 * (0.8 * area_col)
    # Circular spiral hoop shear: phi * (pi/2) * Asp * fyh * Dk / s = 0.85 * (pi/8) * rho_s * fyh * Dk^2 = 0.85 * 0.50 * rho_s * fyh * A_core
    v_s_kn = 0.85 * 0.50 * stirrup_volumetric_ratio * rebar_fy_mpa * 1000.0 * area_core
    v_shear_cap_col_kn = v_c_kn + v_s_kn
    shear_protection_ratio = v_shear_cap_col_kn / max(v_plastic_col_kn, 1.0)
    e2_passed = axial_ratio_passed and (m_yield_knm > 1e-3) and (mu_demand <= allowable_mu) and (shear_protection_ratio >= 1.20)

    return {
        "code": "JTG/T 2231-01-2020",
        "status": "passed" if (e1_passed and e2_passed) else "failed",
        "fundamental_period_s": round(t1_s, 4),
        "pier_lateral_stiffness_kn_m": round(k_pier_kn_m, 1),
        "axial_compression_ratio": round(axial_ratio, 4),
        "max_axial_compression_ratio": round(max_axial_load_ratio, 3),
        "axial_ratio_passed": bool(axial_ratio_passed),
        "e1_check": {
            "sa_g": round(sa_e1_g, 4),
            "base_shear_kn": round(v_e1_kn, 2),
            "moment_demand_per_col_knm": round(m_e1_per_col_knm, 2),
            "moment_yield_capacity_knm": round(m_yield_knm, 2),
            "top_displacement_mm": round(disp_e1_mm, 2),
            "axial_compression_ratio": round(axial_ratio, 4),
            "passed": bool(e1_passed),
        },
        "e2_check": {
            "sa_g": round(sa_e2_g, 4),
            "yield_displacement_mm": round(disp_yield_mm, 2),
            "demand_displacement_mm": round(disp_e2_demand_mm, 2),
            "ultimate_displacement_mm": round(disp_u_mm, 2),
            "ductility_demand_mu": round(mu_demand, 3),
            "allowable_ductility_mu": round(allowable_mu, 3),
            "plastic_shear_demand_kn": round(v_plastic_col_kn, 2),
            "shear_capacity_kn": round(v_shear_cap_col_kn, 2),
            "shear_protection_ratio": round(shear_protection_ratio, 3),
            "passed": bool(e2_passed),
        },
    }


def _eval_c1_reverse_parabola(
    xs: np.ndarray,
    x_a: float,
    v_a: float,
    x_b: float,
    v_b: float,
    x_inf: float,
) -> np.ndarray:
    """Evaluate exact C1-continuous two-parabola reverse curve between horizontal vertices (x_a, v_a) and (x_b, v_b).

    Inflection point at `x_inf in (x_a, x_b)`:
      v(x) = v_a + ((v_b - v_a) / (beta * D^2)) * (x - x_a)^2,          x in [x_a, x_inf]
      v(x) = v_b - ((v_b - v_a) / ((1 - beta) * D^2)) * (x - x_b)^2,    x in [x_inf, x_b]
    where D = x_b - x_a and beta = (x_inf - x_a) / D.
    """
    d = max(x_b - x_a, 1e-9)
    beta = min(0.95, max(0.05, (x_inf - x_a) / d))
    dv = v_b - v_a
    c1 = dv / (beta * d * d)
    c2 = -dv / ((1.0 - beta) * d * d)
    return np.where(xs <= x_inf, v_a + c1 * ((xs - x_a) ** 2), v_b + c2 * ((xs - x_b) ** 2))


def _eval_filleted_waypoints_mm(
    xs_m: np.ndarray,
    wx_m: np.ndarray,
    wv_mm: np.ndarray,
    wr_mm: np.ndarray,
) -> np.ndarray:
    """Evaluate piecewise-linear tendon profile with tangent circular-arc fillets in true (x_mm, v_mm) space."""
    pts_x = wx_m * 1000.0
    pts_v = wv_mm.astype(float)
    n_pts = len(pts_x)
    if n_pts == 2:
        dx = max(pts_x[1] - pts_x[0], 1e-6)
        xq_mm = np.clip(xs_m * 1000.0, pts_x[0], pts_x[-1])
        return pts_v[0] + ((xq_mm - pts_x[0]) / dx) * (pts_v[1] - pts_v[0])

    # Build straight + circular-arc primitives in true (x_mm, v_mm) plane
    tangents_t = np.zeros(n_pts, dtype=float)
    arcs: dict[int, tuple[float, float, float, float, float, float]] = {}
    seg_dirs: list[tuple[float, float, float]] = []
    for i in range(n_pts - 1):
        dx = pts_x[i + 1] - pts_x[i]
        dv = pts_v[i + 1] - pts_v[i]
        seg_len = max(math.hypot(dx, dv), 1e-6)
        seg_dirs.append((dx / seg_len, dv / seg_len, seg_len))

    for i in range(1, n_pts - 1):
        r_req = float(wr_mm[i])
        if r_req <= 1e-6:
            continue
        ux1, uv1, len1 = seg_dirs[i - 1]
        ux2, uv2, len2 = seg_dirs[i]
        dot_u = max(-1.0, min(1.0, ux1 * ux2 + uv1 * uv2))
        delta = math.acos(dot_u)
        if delta < 1e-5:
            continue
        tan_half = math.tan(0.5 * delta)
        max_t = 0.45 * min(len1, len2)
        t_len = min(r_req * tan_half, max_t)
        r_eff = t_len / max(tan_half, 1e-9)
        tangents_t[i] = t_len
        p_in_x = pts_x[i] - t_len * ux1
        p_in_v = pts_v[i] - t_len * uv1
        p_out_x = pts_x[i] + t_len * ux2
        p_out_v = pts_v[i] + t_len * uv2
        cross_z = ux1 * uv2 - uv1 * ux2
        nx, nv = (-uv1, ux1) if cross_z > 0.0 else (uv1, -ux1)
        cx = p_in_x + r_eff * nx
        cv = p_in_v + r_eff * nv
        sign_arc = -1.0 if cross_z > 0.0 else 1.0  # lower vs upper semicircle relative to cv
        arcs[i] = (p_in_x, p_out_x, cx, cv, r_eff, sign_arc)

    xq_all = np.clip(xs_m * 1000.0, pts_x[0], pts_x[-1])
    out = np.zeros_like(xq_all, dtype=float)
    # Linear segments between fillet tangent points
    for i in range(n_pts - 1):
        ux, uv, seg_len = seg_dirs[i]
        s_start = tangents_t[i]
        s_end = max(s_start, seg_len - tangents_t[i + 1])
        x_a = pts_x[i] + s_start * ux
        v_a = pts_v[i] + s_start * uv
        x_b = pts_x[i] + s_end * ux
        v_b = pts_v[i] + s_end * uv
        mask = (xq_all >= x_a - 1e-6) & (xq_all <= x_b + 1e-6)
        if np.any(mask):
            dx_ab = max(x_b - x_a, 1e-6)
            out[mask] = v_a + ((xq_all[mask] - x_a) / dx_ab) * (v_b - v_a)

    # Circular-arc fillets at interior bend vertices
    for _i, (x_in, x_out, cx, cv, r_eff, sign_arc) in arcs.items():
        mask = (xq_all >= x_in - 1e-6) & (xq_all <= x_out + 1e-6)
        if np.any(mask):
            dx_c = np.clip(xq_all[mask] - cx, -r_eff, r_eff)
            out[mask] = cv + sign_arc * np.sqrt(np.maximum(0.0, r_eff * r_eff - dx_c * dx_c))
    return out


def _eval_waypoints_preserving_anchorage_angle(
    xs_m: np.ndarray,
    wx: np.ndarray,
    wv: np.ndarray,
    wps: Sequence[Mapping[str, Any]],
    *,
    coord_radius_key: str = "r_mm",
) -> tuple[np.ndarray, list[float]]:
    """Interpolate user tendon waypoints while strictly preserving beam-end inclined anchorage angles."""
    n_pts = len(wx)
    if np.any(np.diff(wx) <= 1e-9):
        raise ValueError("tendon waypoint x_m coordinates must be strictly increasing")
    if n_pts == 2:
        return _eval_filleted_waypoints_mm(xs_m, wx, wv, np.zeros(2, dtype=float)), []

    has_explicit_r = any((coord_radius_key in w) or ("r_m" in w) or ("r_mm" in w) for w in wps)
    has_flat_seg = any(abs(float(wv[i + 1] - wv[i])) <= 1e-6 and np.ptp(wv) > 1e-6 for i in range(n_pts - 1))
    if has_explicit_r or has_flat_seg:
        wr = np.zeros(n_pts, dtype=float)
        for i in range(1, n_pts - 1):
            w = wps[i]
            if coord_radius_key in w and w[coord_radius_key] is not None:
                wr[i] = float(w[coord_radius_key])
            elif "r_mm" in w and w["r_mm"] is not None:
                wr[i] = float(w["r_mm"])
            elif "r_m" in w and w["r_m"] is not None:
                wr[i] = float(w["r_m"]) * 1000.0
            else:
                wr[i] = 10000.0
        return _eval_filleted_waypoints_mm(xs_m, wx, wv, wr), []

    if n_pts == 3:
        x0, x1, x2 = float(wx[0]), float(wx[1]), float(wx[2])
        v0, v1, v2 = float(wv[0]), float(wv[1]), float(wv[2])
        xq = np.clip(xs_m, x0, x2)
        if (v1 - v0) * (v2 - v1) <= 0.0:
            # Interior trough/crest at (x1, v1): C1 half-parabolas with true inclined slopes at x0 and x2!
            left_p = v1 + (v0 - v1) * (((xq - x1) / max(x1 - x0, 1e-9)) ** 2)
            right_p = v1 + (v2 - v1) * (((xq - x1) / max(x2 - x1, 1e-9)) ** 2)
            return np.where(xq <= x1, left_p, right_p), []
        # Monotone 3-point profile: smooth filleted segments without overshoot
        wr_mono = np.array([0.0, 10000.0, 0.0], dtype=float)
        return _eval_filleted_waypoints_mm(xs_m, wx, wv, wr_mono), []

    # n_pts >= 4: check whether interior points alternate as span troughs & pier crests
    interior_extrema = all(
        (wv[k] - wv[k - 1]) * (wv[k + 1] - wv[k]) <= 0.0 for k in range(1, n_pts - 1)
    )
    if not interior_extrema:
        wr_def = np.array([0.0, *[10000.0] * (n_pts - 2), 0.0], dtype=float)
        return _eval_filleted_waypoints_mm(xs_m, wx, wv, wr_def), []

    vals = np.zeros_like(xs_m, dtype=float)
    inf_stations: list[float] = []
    for seg_i in range(n_pts - 1):
        x0, x1 = float(wx[seg_i]), float(wx[seg_i + 1])
        v0, v1 = float(wv[seg_i]), float(wv[seg_i + 1])
        m_seg = (
            (xs_m >= x0 - 1e-9) & (xs_m <= x1 + 1e-9)
            if seg_i == n_pts - 2
            else (xs_m >= x0 - 1e-9) & (xs_m < x1 + 1e-9)
        )
        xq = xs_m[m_seg]
        if seg_i == 0:
            # Left anchorage x0 (inclined) -> first interior extremum x1 (horizontal tangent)
            vals[m_seg] = v1 + (v0 - v1) * (((xq - x1) / max(x1 - x0, 1e-9)) ** 2)
        elif seg_i == n_pts - 2:
            # Last interior extremum x0 (horizontal tangent) -> right anchorage x1 (inclined)
            vals[m_seg] = v0 + (v1 - v0) * (((xq - x0) / max(x1 - x0, 1e-9)) ** 2)
        else:
            x_inf_seg = float(wps[seg_i].get("inflection_x_m", 0.5 * (x0 + x1)))
            vals[m_seg] = _eval_c1_reverse_parabola(xq, x0, v0, x1, v1, x_inf_seg)
            inf_stations.append(round(x_inf_seg, 6))
    return vals, inf_stations


def _sample_continuous_multi_span_coord(
    xs_m: np.ndarray,
    spans: Sequence[float],
    *,
    v_end_left: float,
    v_end_right: float,
    v_mids: Sequence[float],
    v_piers: Sequence[float],
    inflection_ratio: float,
    side_span_low_ratio: float = 0.40,
) -> tuple[np.ndarray, list[float]]:
    """Evaluate a C1-continuous multi-span piecewise-parabolic profile with pier hogging crests & span sagging troughs."""
    n_spans = len(spans)
    alpha = min(0.35, max(0.05, float(inflection_ratio)))
    low_ratio = min(0.60, max(0.30, float(side_span_low_ratio)))

    sup_xs = [0.0]
    for s in spans:
        sup_xs.append(sup_xs[-1] + float(s))

    vals = np.zeros_like(xs_m, dtype=float)
    inflection_xs: list[float] = []

    for s_idx, sp in enumerate(spans):
        x_l = sup_xs[s_idx]
        x_r = sup_xs[s_idx + 1]
        v_mid = float(v_mids[s_idx])
        mask = (xs_m >= x_l - 1e-9) & (xs_m <= x_r + 1e-9) if s_idx == n_spans - 1 else (xs_m >= x_l - 1e-9) & (xs_m < x_r + 1e-9)
        xq = xs_m[mask]

        if n_spans == 1:
            half_l = max(0.5 * sp, 1e-9)
            x_low = x_l + half_l
            vals[mask] = np.where(
                xq <= x_low,
                v_mid + (v_end_left - v_mid) * (((xq - x_low) / half_l) ** 2),
                v_mid + (v_end_right - v_mid) * (((xq - x_low) / half_l) ** 2),
            )
            continue

        if s_idx == 0:
            # Left side span: anchored at x_l (v_end_left) -> trough at x_low -> inflection -> high crest at pier 1
            x_low = x_l + low_ratio * sp
            x_inf = x_r - alpha * sp
            inflection_xs.append(round(x_inf, 6))
            v_pier_r = float(v_piers[0])
            left_parab = v_mid + (v_end_left - v_mid) * (((xq - x_low) / max(x_low - x_l, 1e-9)) ** 2)
            right_rev = _eval_c1_reverse_parabola(xq, x_low, v_mid, x_r, v_pier_r, x_inf)
            vals[mask] = np.where(xq <= x_low, left_parab, right_rev)
        elif s_idx == n_spans - 1:
            # Right side span: high crest at last pier -> inflection -> trough at x_low -> anchored at x_r (v_end_right)
            x_low = x_r - low_ratio * sp
            x_inf = x_l + alpha * sp
            inflection_xs.append(round(x_inf, 6))
            v_pier_l = float(v_piers[s_idx - 1])
            left_rev = _eval_c1_reverse_parabola(xq, x_l, v_pier_l, x_low, v_mid, x_inf)
            right_parab = v_mid + (v_end_right - v_mid) * (((xq - x_low) / max(x_r - x_low, 1e-9)) ** 2)
            vals[mask] = np.where(xq <= x_low, left_rev, right_parab)
        else:
            # Interior span: pier s_idx-1 crest -> inflection -> mid-span trough -> inflection -> pier s_idx crest
            x_low = x_l + 0.5 * sp
            x_inf_l = x_l + alpha * sp
            x_inf_r = x_r - alpha * sp
            inflection_xs.append(round(x_inf_l, 6))
            inflection_xs.append(round(x_inf_r, 6))
            v_pier_l = float(v_piers[s_idx - 1])
            v_pier_r = float(v_piers[s_idx])
            left_rev = _eval_c1_reverse_parabola(xq, x_l, v_pier_l, x_low, v_mid, x_inf_l)
            right_rev = _eval_c1_reverse_parabola(xq, x_low, v_mid, x_r, v_pier_r, x_inf_r)
            vals[mask] = np.where(xq <= x_low, left_rev, right_rev)

    return vals, sorted(set(inflection_xs))


def audit_3d_tendon_spatial_collision(
    tendons: Sequence[Mapping[str, Any]],
    *,
    beam_length_m: float = 30.0,
    spans_m: Sequence[float] | None = None,
    web_width_mm: float = 200.0,
    girder_height_mm: float = 1600.0,
    min_clear_duct_spacing_mm: float | None = 50.0,
    clearance_mode: Literal["explicit", "code_default"] = "explicit",
    use_code_default: bool = False,
    min_concrete_cover_mm: float = 40.0,
    inflection_ratio: float = 0.20,
    n_samples: int = 81,
) -> dict[str, Any]:
    """Audit 3D prestressing tendon ducts for spatial duct-to-duct collision and minimum concrete cover.

    Supports both:
    1. Single-span symmetric parabolic tendons (`y_end_mm`, `y_mid_mm`, `z_end_mm`, `z_mid_mm`);
    2. Multi-span continuous C1 piecewise-parabolic / inflection-point tendons (`spans_m=[...]`, plus
       `y_pier_mm` or `y_piers_mm` high over interior piers, `y_mid_mm` or `y_mids_mm` low in span positive zones,
       `y_end_mm` / `y_end_left_mm` / `y_end_right_mm` at end anchorages, and corresponding `z_*` lateral offsets,
       or explicit `waypoints` `[{"x_m", "y_mm", "z_mm"}, ...]`).

    Clearance threshold modes:
    - Explicit mode (default when `min_clear_duct_spacing_mm` is given and `clearance_mode='explicit'`,
      `use_code_default=False`): strictly enforces `req_c = min_clear_duct_spacing_mm` without silent override.
    - Code default mode (`min_clear_duct_spacing_mm=None`, `clearance_mode='code_default'`, or `use_code_default=True`):
      enforces JTG 3362-2018 duct spacing rule `req_c = max(base_min_mm, 0.5 * (d_i + d_j))`.
    """
    if len(tendons) < 1:
        raise ValueError("at least 1 tendon profile is required")
    if min_clear_duct_spacing_mm is not None and float(min_clear_duct_spacing_mm) < 0.0:
        raise ValueError(f"min_clear_duct_spacing_mm must be >= 0, got {min_clear_duct_spacing_mm}")
    mode_norm = str(clearance_mode).strip().lower()
    if mode_norm not in {"explicit", "code_default", "jtg_code", "code"}:
        raise ValueError(f"unsupported clearance_mode {clearance_mode!r}")
    code_rule_active = bool(use_code_default or min_clear_duct_spacing_mm is None or mode_norm != "explicit")
    base_req_mm = 50.0 if min_clear_duct_spacing_mm is None else float(min_clear_duct_spacing_mm)

    spans_list = [float(s) for s in spans_m] if spans_m is not None else None
    if spans_list is not None:
        if not spans_list or any(s <= 0.0 for s in spans_list):
            raise ValueError(f"spans_m must contain positive span lengths, got {spans_list}")
        total_length_m = float(sum(spans_list))
    else:
        if beam_length_m <= 0.0:
            raise ValueError(f"beam_length_m must be > 0, got {beam_length_m}")
        total_length_m = float(beam_length_m)

    n_grid = max(11, int(n_samples))
    if spans_list is not None and len(spans_list) >= 2:
        n_grid = max(n_grid, 40 * len(spans_list) + 1)
    base_xs = np.linspace(0.0, total_length_m, n_grid)
    extra_wp_xs: list[float] = []
    for t in tendons:
        if t.get("waypoints"):
            for w in t["waypoints"]:
                xw = float(w["x_m"])
                if 0.0 <= xw <= total_length_m:
                    extra_wp_xs.append(xw)
        if t.get("x_start_m") is not None:
            extra_wp_xs.append(max(0.0, min(total_length_m, float(t["x_start_m"]))))
        if t.get("x_end_m") is not None:
            extra_wp_xs.append(max(0.0, min(total_length_m, float(t["x_end_m"]))))

    if (spans_list is not None and len(spans_list) >= 2) or extra_wp_xs:
        key_pts = [0.0, total_length_m, *extra_wp_xs]
        if spans_list is not None and len(spans_list) >= 2:
            cur = 0.0
            for s_i, sp in enumerate(spans_list):
                alpha_k = min(0.35, max(0.05, float(inflection_ratio)))
                if s_i > 0:
                    key_pts.append(cur + alpha_k * sp)
                if s_i < len(spans_list) - 1:
                    key_pts.append(cur + (1.0 - alpha_k) * sp)
                low_r = 0.40 if s_i == 0 else (0.60 if s_i == len(spans_list) - 1 else 0.50)
                key_pts.append(cur + low_r * sp)
                cur += sp
                key_pts.append(cur)
        xs_m = np.unique(np.round(np.concatenate([base_xs, np.array(key_pts, dtype=float)]), 8))
    else:
        xs_m = base_xs

    norm_u = (xs_m - 0.5 * total_length_m) / max(0.5 * total_length_m, 1e-6)  # [-1, +1]

    sampled: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    min_cover_observed = float("inf")
    all_inflection_stations: set[float] = set()

    for idx, t in enumerate(tendons):
        tid = str(t.get("id") or t.get("tendon_id") or f"N{idx + 1}")
        d_duct = float(t.get("duct_diameter_mm", 70.0))
        if d_duct <= 0.0:
            raise ValueError(f"duct_diameter_mm must be > 0 for tendon {tid!r}")

        t_spans = [float(s) for s in t["spans_m"]] if t.get("spans_m") is not None else spans_list
        has_continuous_keys = (
            (t_spans is not None and len(t_spans) >= 2)
            or ("y_pier_mm" in t)
            or ("y_piers_mm" in t)
            or str(t.get("profile_type", "")).lower() in {"continuous", "continuous_parabolic", "multi_span"}
        )

        if t.get("waypoints"):
            wps = sorted(t["waypoints"], key=lambda w: float(w["x_m"]))
            if len(wps) < 2:
                raise ValueError(f"tendon {tid!r} waypoints requires at least 2 points")
            wx = np.array([float(w["x_m"]) for w in wps], dtype=float)
            wy = np.array([float(w["y_mm"]) for w in wps], dtype=float)
            wz = np.array([float(w.get("z_mm", 0.0)) for w in wps], dtype=float)
            x_start_t = float(t.get("x_start_m", wx[0]))
            x_end_t = float(t.get("x_end_m", wx[-1]))
            ys, inf_y = _eval_waypoints_preserving_anchorage_angle(xs_m, wx, wy, wps, coord_radius_key="r_vert_mm")
            zs, inf_z = _eval_waypoints_preserving_anchorage_angle(xs_m, wx, wz, wps, coord_radius_key="r_plan_mm")
            all_inflection_stations.update(inf_y)
            all_inflection_stations.update(inf_z)
            profile_kind = "piecewise_waypoints"
        elif has_continuous_keys:
            x_start_t = float(t.get("x_start_m", 0.0))
            x_end_t = float(t.get("x_end_m", total_length_m))
            eff_spans = t_spans if (t_spans is not None and len(t_spans) >= 2) else [0.5 * total_length_m, 0.5 * total_length_m]
            n_sp = len(eff_spans)
            n_int_piers = n_sp - 1
            y_end_l = float(t.get("y_end_left_mm", t.get("y_end_mm", 800.0)))
            y_end_r = float(t.get("y_end_right_mm", t.get("y_end_mm", y_end_l)))
            if "y_mids_mm" in t and t["y_mids_mm"] is not None:
                y_mids = [float(v) for v in t["y_mids_mm"]]
                if len(y_mids) != n_sp:
                    raise ValueError(f"y_mids_mm length ({len(y_mids)}) must match span count ({n_sp})")
            else:
                y_mids = [float(t.get("y_mid_mm", 180.0))] * n_sp

            if "y_piers_mm" in t and t["y_piers_mm"] is not None:
                y_piers = [float(v) for v in t["y_piers_mm"]]
                if len(y_piers) != n_int_piers:
                    raise ValueError(f"y_piers_mm length ({len(y_piers)}) must match interior pier count ({n_int_piers})")
            else:
                default_pier_y = float(t.get("y_pier_mm", girder_height_mm - 200.0))
                y_piers = [default_pier_y] * n_int_piers

            z_end_l = float(t.get("z_end_left_mm", t.get("z_end_mm", 0.0)))
            z_end_r = float(t.get("z_end_right_mm", t.get("z_end_mm", z_end_l)))
            z_mids = (
                [float(v) for v in t["z_mids_mm"]]
                if t.get("z_mids_mm") is not None
                else [float(t.get("z_mid_mm", 0.0))] * n_sp
            )
            z_piers = (
                [float(v) for v in t["z_piers_mm"]]
                if t.get("z_piers_mm") is not None
                else [float(t.get("z_pier_mm", t.get("z_mid_mm", 0.0)))] * n_int_piers
            )
            t_inf_ratio = float(t.get("inflection_ratio", inflection_ratio))
            t_low_ratio = float(t.get("side_span_low_ratio", 0.40))
            ys, inf_xs = _sample_continuous_multi_span_coord(
                xs_m,
                eff_spans,
                v_end_left=y_end_l,
                v_end_right=y_end_r,
                v_mids=y_mids,
                v_piers=y_piers,
                inflection_ratio=t_inf_ratio,
                side_span_low_ratio=t_low_ratio,
            )
            zs, _ = _sample_continuous_multi_span_coord(
                xs_m,
                eff_spans,
                v_end_left=z_end_l,
                v_end_right=z_end_r,
                v_mids=z_mids,
                v_piers=z_piers,
                inflection_ratio=t_inf_ratio,
                side_span_low_ratio=t_low_ratio,
            )
            all_inflection_stations.update(inf_xs)
            profile_kind = "continuous_piecewise_parabolic"
        else:
            x_start_t = float(t.get("x_start_m", 0.0))
            x_end_t = float(t.get("x_end_m", total_length_m))
            y_end = float(t.get("y_end_mm", 800.0))
            y_mid = float(t.get("y_mid_mm", 160.0))
            z_end = float(t.get("z_end_mm", 0.0))
            z_mid = float(t.get("z_mid_mm", 0.0))
            ys = y_mid + (y_end - y_mid) * (norm_u**2)
            zs = z_mid + (z_end - z_mid) * (norm_u**2)
            profile_kind = "single_span_parabolic"

        if x_end_t <= x_start_t + 1e-6:
            raise ValueError(f"tendon {tid!r} active span [{x_start_t}, {x_end_t}] must have x_end_m > x_start_m")
        active_mask = (xs_m >= x_start_t - 1e-7) & (xs_m <= x_end_t + 1e-7)
        if not np.any(active_mask):
            active_mask[int(np.argmin(np.abs(xs_m - 0.5 * (x_start_t + x_end_t))))] = True

        sampled.append(
            {
                "id": tid,
                "duct_d": d_duct,
                "ys": ys,
                "zs": zs,
                "x_start_m": x_start_t,
                "x_end_m": x_end_t,
                "active_mask": active_mask,
                "profile_kind": profile_kind,
            }
        )

        # Concrete cover to soffit, top deck, and web side faces strictly within [x_start_m, x_end_m]!
        ys_act = ys[active_mask]
        zs_act = zs[active_mask]
        soffit_clear = float(np.min(ys_act - 0.5 * d_duct))
        top_clear = float(np.min(girder_height_mm - (ys_act + 0.5 * d_duct)))
        side_clear = float(np.min(0.5 * web_width_mm - (np.abs(zs_act) + 0.5 * d_duct)))
        local_min_cover = min(soffit_clear, top_clear, side_clear)
        min_cover_observed = min(min_cover_observed, local_min_cover)
        if local_min_cover < min_concrete_cover_mm - 1e-6:
            issues.append(
                {
                    "code": "TENDON_COVER_INSUFFICIENT",
                    "tendon_id": tid,
                    "observed_cover_mm": round(local_min_cover, 2),
                    "required_cover_mm": round(min_concrete_cover_mm, 2),
                }
            )

    min_pair_clear = float("inf")
    worst_pair_info: dict[str, Any] | None = None
    for i in range(len(sampled)):
        for j in range(i + 1, len(sampled)):
            ti, tj = sampled[i], sampled[j]
            overlap_mask = ti["active_mask"] & tj["active_mask"]
            if not np.any(overlap_mask):
                continue
            overlap_idxs = np.flatnonzero(overlap_mask)
            center_dist = np.hypot(ti["ys"][overlap_idxs] - tj["ys"][overlap_idxs], ti["zs"][overlap_idxs] - tj["zs"][overlap_idxs])
            clear_dist = center_dist - 0.5 * (ti["duct_d"] + tj["duct_d"])
            k_rel = int(np.argmin(clear_dist))
            k_min = int(overlap_idxs[k_rel])
            min_c = float(clear_dist[k_rel])
            req_c = (
                max(base_req_mm, 0.5 * (ti["duct_d"] + tj["duct_d"]))
                if code_rule_active
                else base_req_mm
            )
            if min_c < min_pair_clear:
                min_pair_clear = min_c
                worst_pair_info = {
                    "pair": [ti["id"], tj["id"]],
                    "station_x_m": round(float(xs_m[k_min]), 3),
                    "clear_spacing_mm": round(min_c, 2),
                    "required_clear_mm": round(req_c, 2),
                }
            if min_c < req_c - 1e-6:
                issues.append(
                    {
                        "code": "TENDON_3D_CLASH" if min_c <= 0.0 else "TENDON_DUCT_CLEARANCE_LOW",
                        "pair": [ti["id"], tj["id"]],
                        "station_x_m": round(float(xs_m[k_min]), 3),
                        "clear_spacing_mm": round(min_c, 2),
                        "required_clear_mm": round(req_c, 2),
                    }
                )

    sampled_out = []
    for s in sampled:
        act_idxs = np.flatnonzero(s["active_mask"])
        if len(act_idxs) >= 2:
            i_l0, i_l1 = int(act_idxs[0]), int(act_idxs[1])
            i_r0, i_r1 = int(act_idxs[-2]), int(act_idxs[-1])
            dx_l_mm = max((float(xs_m[i_l1]) - float(xs_m[i_l0])) * 1000.0, 1e-6)
            dx_r_mm = max((float(xs_m[i_r1]) - float(xs_m[i_r0])) * 1000.0, 1e-6)
            ang_l = math.degrees(math.atan(abs(float(s["ys"][i_l1]) - float(s["ys"][i_l0])) / dx_l_mm))
            ang_r = math.degrees(math.atan(abs(float(s["ys"][i_r1]) - float(s["ys"][i_r0])) / dx_r_mm))
        else:
            ang_l = 0.0
            ang_r = 0.0
        sampled_out.append(
            {
                "id": s["id"],
                "profile_kind": s["profile_kind"],
                "x_start_m": round(float(s["x_start_m"]), 4),
                "x_end_m": round(float(s["x_end_m"]), 4),
                "end_angle_left_deg": round(ang_l, 3),
                "end_angle_right_deg": round(ang_r, 3),
                "y_mm": [round(float(v), 3) if ok else None for v, ok in zip(s["ys"], s["active_mask"])],
                "z_mm": [round(float(v), 3) if ok else None for v, ok in zip(s["zs"], s["active_mask"])],
            }
        )

    return {
        "status": "passed" if not issues else "failed",
        "tendon_count": len(sampled),
        "total_length_m": round(total_length_m, 4),
        "clearance_mode": "code_default" if code_rule_active else "explicit",
        "inflection_stations_m": sorted(all_inflection_stations),
        "stations_x_m": [round(float(x), 4) for x in xs_m],
        "sampled_profiles": sampled_out,
        "min_duct_clear_spacing_mm": None if min_pair_clear == float("inf") else round(min_pair_clear, 2),
        "min_concrete_cover_mm": round(min_cover_observed, 2),
        "governing_pair": worst_pair_info,
        "issues": issues,
    }
