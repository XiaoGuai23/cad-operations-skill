"""Advanced Highway Bridge Engineering Module (Continuous Box-Girder, Curved/Skew, E1/E2 Seismic & 3D Tendon Clash).

Extends the simply-supported orthogonal T-girder suite with:
1. Hollow single-cell / multi-cell precast small box-girder & cast-in-place box-girder section properties
   (exact outer-minus-void Green's theorem area, centroid, Ix, Iy, kern, efficiency, and Bredt closed-cell torsion Jt);
2. Multi-span continuous beam finite-element solver supporting equal/unequal spans (e.g. 3x30m or 30+50+30m)
   and two-stage 'precast_then_continuous' (先简支后结构连续) vs 'full_continuous' dead + JTG D60 moving lane envelopes;
3. Horizontal circular curve & skew-angle coordinate stakeout, girder arc-length differentials, and skew amplification;
4. JTG/T 2231-01-2020 E1 / E2 response-spectrum seismic demand & pier plastic-hinge ductility check;
5. 3D spatial prestressing tendon centerline sampling and minimum clear duct-to-duct / cover collision audit.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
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
    cantilever_width_mm: float = 675.0,
    cantilever_tip_thick_mm: float = 150.0,
    n_cells: int = 1,
) -> dict[str, Any]:
    """Compute exact geometric and torsional properties of a single- or multi-cell box girder (mm & m units)."""
    if n_cells < 1 or n_cells > 4:
        raise ValueError(f"n_cells must be in 1..4, got {n_cells}")
    half_top = 0.5 * top_width_mm
    half_bot = 0.5 * bottom_width_mm
    half_neck = max(half_bot, half_top - cantilever_width_mm)
    if height_mm <= top_slab_thick_mm + bottom_slab_thick_mm + 80.0:
        raise ValueError("box girder height_mm too small for top and bottom slabs")

    # Counter-clockwise outer contour (y=0 at bottom soffit, y=height_mm at top deck)
    outer: list[tuple[float, float]] = [
        (-half_bot, 0.0),
        (half_bot, 0.0),
        (half_neck, height_mm - top_slab_thick_mm),
        (half_top, height_mm - cantilever_tip_thick_mm),
        (half_top, height_mm),
        (-half_top, height_mm),
        (-half_top, height_mm - cantilever_tip_thick_mm),
        (-half_neck, height_mm - top_slab_thick_mm),
    ]
    outer_props = compute_polygon_section_properties(outer)
    a_out, sx_out, sy_out, iyy_out, ixx_out = _signed_poly_moments(outer)

    # Inner hollow void cell(s)
    y_void_bot = bottom_slab_thick_mm
    y_void_top = height_mm - top_slab_thick_mm
    inner_bot_clear = bottom_width_mm - (n_cells + 1) * web_thick_mm
    inner_top_clear = 2.0 * half_neck - (n_cells + 1) * web_thick_mm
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

    bot_left_start = -half_bot + web_thick_mm
    top_left_start = -half_neck + web_thick_mm
    for idx in range(n_cells):
        xb0 = bot_left_start + idx * (cell_bot_w + web_thick_mm)
        xb1 = xb0 + cell_bot_w
        xt0 = top_left_start + idx * (cell_top_w + web_thick_mm)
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

    # Bredt closed thin-wall torsion constant Jt = 4 * Am^2 / oint(ds / t)
    am_height = height_mm - 0.5 * (top_slab_thick_mm + bottom_slab_thick_mm)
    am_bot_w = max(80.0, bottom_width_mm - web_thick_mm)
    am_top_w = max(80.0, 2.0 * half_neck - web_thick_mm)
    am_area = 0.5 * (am_bot_w + am_top_w) * am_height
    web_slant = math.hypot(0.5 * (am_top_w - am_bot_w), am_height)
    line_integral_ds_t = (
        am_top_w / top_slab_thick_mm
        + am_bot_w / bottom_slab_thick_mm
        + 2.0 * web_slant / web_thick_mm
    )
    jt_cantilever = (2.0 / 3.0) * cantilever_width_mm * (0.5 * (top_slab_thick_mm + cantilever_tip_thick_mm)) ** 3
    jt_mm4 = 4.0 * (am_area**2) / max(line_integral_ds_t, 1e-6) + jt_cantilever

    return {
        "section_kind": "box_girder",
        "n_cells": n_cells,
        "height_mm": round(height_mm, 2),
        "top_width_mm": round(top_width_mm, 2),
        "bottom_width_mm": round(bottom_width_mm, 2),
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
        "kern_upper_ks_mm": round(kern_upper, 2),
        "kern_lower_kx_mm": round(kern_lower, 2),
        "efficiency_rho": round(rho, 4),
        "passes_efficiency": bool(rho >= 0.50),
        "section_m": {
            "area_m2": round(net_area * 1e-6, 5),
            "ix_m4": round(ix_c * 1e-12, 6),
            "iy_m4": round(iy_c * 1e-12, 6),
            "jt_m4": round(jt_mm4 * 1e-12, 6),
            "y_bot_m": round(y_bot * 1e-3, 4),
            "y_top_m": round(y_top * 1e-3, 4),
        },
        "outer_polygon_mm": [[round(x, 2), round(y, 2)] for x, y in outer],
        "void_polygons_mm": [[[round(x, 2), round(y, 2)] for x, y in lp] for lp in void_loops],
    }


def solve_continuous_bridge_superstructure(
    *,
    spans_m: Sequence[float] = (30.0, 30.0, 30.0),
    construction_method: Literal["precast_then_continuous", "full_continuous"] = "precast_then_continuous",
    section_area_m2: float = 1.12,
    section_ix_m4: float = 0.44,
    concrete_ec_mpa: float = 34500.0,
    concrete_unit_weight_kn_m3: float = 26.0,
    superimposed_dead_kn_m: float = 12.5,
    m_cq: float = 0.72,
    m_oq: float = 0.85,
    load_grade: Literal["highway-I", "highway-II"] = "highway-I",
    safety_factor_gamma0: float = 1.1,
    elements_per_span: int = 8,
) -> dict[str, Any]:
    """Solve multi-span continuous bridge envelopes using 1D Hermitian Euler-Bernoulli stiffness FEM."""
    spans = [float(s) for s in spans_m]
    if not spans or any(s <= 2.0 for s in spans):
        raise ValueError(f"spans_m must contain spans > 2.0 m, got {spans}")
    n_spans = len(spans)
    ne_span = max(4, int(elements_per_span))
    total_el = n_spans * ne_span
    n_nodes = total_el + 1
    ei = concrete_ec_mpa * 1000.0 * section_ix_m4  # kN * m^2

    # Node coordinates and support node indices
    xs: list[float] = [0.0]
    support_nodes: list[int] = [0]
    cur_x = 0.0
    for sp in spans:
        dx = sp / ne_span
        for _ in range(ne_span):
            cur_x += dx
            xs.append(cur_x)
        support_nodes.append(len(xs) - 1)

    ndof = 2 * n_nodes  # (w_i, theta_i) per node
    k_global = np.zeros((ndof, ndof), dtype=float)
    el_lengths: list[float] = []
    for e in range(total_el):
        L = xs[e + 1] - xs[e]
        el_lengths.append(L)
        c = ei / (L**3)
        ke = c * np.array(
            [
                [12.0, 6.0 * L, -12.0, 6.0 * L],
                [6.0 * L, 4.0 * L * L, -6.0 * L, 2.0 * L * L],
                [-12.0, -6.0 * L, 12.0, -6.0 * L],
                [6.0 * L, 2.0 * L * L, -6.0 * L, 4.0 * L * L],
            ],
            dtype=float,
        )
        dofs = [2 * e, 2 * e + 1, 2 * (e + 1), 2 * (e + 1) + 1]
        k_global[np.ix_(dofs, dofs)] += ke

    fixed_dofs = {2 * sn for sn in support_nodes}  # w = 0 at every pier/abutment support
    free_dofs = [d for d in range(ndof) if d not in fixed_dofs]
    k_ff = k_global[np.ix_(free_dofs, free_dofs)]
    k_ff_inv = np.linalg.inv(k_ff)

    def _solve_nodal_forces(f_vec: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        u = np.zeros(ndof, dtype=float)
        u[free_dofs] = k_ff_inv @ f_vec[free_dofs]
        m_nodes = np.zeros(n_nodes, dtype=float)
        v_max_nodes = np.zeros(n_nodes, dtype=float)
        counts = np.zeros(n_nodes, dtype=float)
        reactions = np.array([(k_global[2 * sn, :] @ u) - f_vec[2 * sn] for sn in support_nodes], dtype=float)
        for e in range(total_el):
            L = el_lengths[e]
            dofs = [2 * e, 2 * e + 1, 2 * (e + 1), 2 * (e + 1) + 1]
            ue = u[dofs]
            c = ei / (L**3)
            ke = c * np.array(
                [
                    [12.0, 6.0 * L, -12.0, 6.0 * L],
                    [6.0 * L, 4.0 * L * L, -6.0 * L, 2.0 * L * L],
                    [-12.0, -6.0 * L, 12.0, -6.0 * L],
                    [6.0 * L, 2.0 * L * L, -6.0 * L, 4.0 * L * L],
                ],
                dtype=float,
            )
            fe_int = ke @ ue
            # Sagging positive convention: left end M_sag = -fe_int[1], right end M_sag = +fe_int[3]
            m_left = -fe_int[1]
            m_right = fe_int[3]
            m_nodes[e] += m_left
            counts[e] += 1.0
            m_nodes[e + 1] += m_right
            counts[e + 1] += 1.0
            v_el = max(abs(fe_int[0]), abs(fe_int[2]))
            v_max_nodes[e] = max(v_max_nodes[e], v_el)
            v_max_nodes[e + 1] = max(v_max_nodes[e + 1], v_el)
        return m_nodes / np.maximum(counts, 1.0), v_max_nodes, reactions

    def _udl_on_span(span_idx: int, q_down_kn_m: float) -> tuple[np.ndarray, np.ndarray]:
        """Return (nodal_load_vec, fixed_end_moment_correction) for downward UDL q on span_idx."""
        f = np.zeros(ndof, dtype=float)
        m_fem = np.zeros(n_nodes, dtype=float)
        cnt = np.zeros(n_nodes, dtype=float)
        for e in range(span_idx * ne_span, (span_idx + 1) * ne_span):
            L = el_lengths[e]
            # Downward load is negative w: f_e = -q * [L/2, L^2/12, L/2, -L^2/12]
            f[2 * e] += -0.5 * q_down_kn_m * L
            f[2 * e + 1] += -(q_down_kn_m * L * L) / 12.0
            f[2 * (e + 1)] += -0.5 * q_down_kn_m * L
            f[2 * (e + 1) + 1] += +(q_down_kn_m * L * L) / 12.0
            m_fem[e] += -(q_down_kn_m * L * L) / 12.0
            cnt[e] += 1.0
            m_fem[e + 1] += -(q_down_kn_m * L * L) / 12.0
            cnt[e + 1] += 1.0
        return f, np.where(cnt > 0, m_fem / np.maximum(cnt, 1.0), 0.0)

    g1 = section_area_m2 * concrete_unit_weight_kn_m3  # precast self-weight
    g2 = superimposed_dead_kn_m  # stage-2 superimposed dead load

    # Stage 1 dead load
    m_g1 = np.zeros(n_nodes, dtype=float)
    v_g1 = np.zeros(n_nodes, dtype=float)
    r_g1 = np.zeros(len(support_nodes), dtype=float)
    if construction_method == "precast_then_continuous":
        for s_idx, sp in enumerate(spans):
            x0 = xs[s_idx * ne_span]
            for i in range(s_idx * ne_span, (s_idx + 1) * ne_span + 1):
                xi = xs[i] - x0
                m_g1[i] = 0.5 * g1 * xi * (sp - xi)
                v_g1[i] = max(v_g1[i], abs(g1 * (0.5 * sp - xi)))
            r_g1[s_idx] += 0.5 * g1 * sp
            r_g1[s_idx + 1] += 0.5 * g1 * sp
    else:
        f_all_g1 = np.zeros(ndof, dtype=float)
        mfem_g1 = np.zeros(n_nodes, dtype=float)
        for s_idx in range(n_spans):
            fs, mf = _udl_on_span(s_idx, g1)
            f_all_g1 += fs
            mfem_g1 += mf
        m_hom, v_hom, r_hom = _solve_nodal_forces(f_all_g1)
        m_g1 = m_hom + mfem_g1 / 2.0
        v_g1 = v_hom + 0.5 * g1 * (max(spans) / ne_span)
        r_g1 = -r_hom

    # Stage 2 superimposed dead load (always on continuous structure)
    f_all_g2 = np.zeros(ndof, dtype=float)
    mfem_g2 = np.zeros(n_nodes, dtype=float)
    for s_idx in range(n_spans):
        fs, mf = _udl_on_span(s_idx, g2)
        f_all_g2 += fs
        mfem_g2 += mf
    m_g2_hom, v_g2_hom, r_g2_hom = _solve_nodal_forces(f_all_g2)
    m_g2 = m_g2_hom + mfem_g2 / 2.0
    v_g2 = v_g2_hom + 0.5 * g2 * (max(spans) / ne_span)
    r_g2 = -r_g2_hom

    # JTG D60-2015 lane load parameters based on max span
    l_max = max(spans)
    grade_scale = 1.0 if load_grade == "highway-I" else 0.75
    qk = 10.5 * grade_scale
    pk = (270.0 if l_max <= 5.0 else min(360.0, 270.0 + 2.0 * (l_max - 5.0))) * grade_scale
    freq_hz = (math.pi / (2.0 * l_max * l_max)) * math.sqrt((ei * 1000.0) / max(section_area_m2 * 2600.0, 1.0))
    mu = 0.05 if freq_hz < 1.5 else (0.45 if freq_hz > 14.0 else 0.1767 * math.log(freq_hz) - 0.0157)
    live_scale_m = (1.0 + mu) * m_cq
    live_scale_v = (1.0 + mu) * m_oq

    # Span-by-span live UDL + moving concentrated Pk envelope
    m_live_pos = np.zeros(n_nodes, dtype=float)
    m_live_neg = np.zeros(n_nodes, dtype=float)
    v_live_max = np.zeros(n_nodes, dtype=float)
    r_live_max = np.zeros(len(support_nodes), dtype=float)

    for s_idx in range(n_spans):
        fs, mf = _udl_on_span(s_idx, qk * live_scale_m)
        ms, vs, rs = _solve_nodal_forces(fs)
        ms_tot = ms + mf / 2.0
        m_live_pos += np.maximum(ms_tot, 0.0)
        m_live_neg += np.minimum(ms_tot, 0.0)
        v_live_max += vs * (live_scale_v / max(live_scale_m, 1e-6))
        r_live_max += np.maximum(-rs, 0.0)

    # Moving concentrated load Pk at every interior node -> pick worst positive & worst negative
    pk_pos = np.zeros(n_nodes, dtype=float)
    pk_neg = np.zeros(n_nodes, dtype=float)
    pk_v = np.zeros(n_nodes, dtype=float)
    pk_r = np.zeros(len(support_nodes), dtype=float)
    for load_node in range(n_nodes):
        if load_node in support_nodes:
            idx_sup = support_nodes.index(load_node)
            pk_r[idx_sup] = max(pk_r[idx_sup], pk * live_scale_v)
            continue
        fp = np.zeros(ndof, dtype=float)
        fp[2 * load_node] = -pk * live_scale_m
        mp, vp, rp = _solve_nodal_forces(fp)
        pk_pos = np.maximum(pk_pos, mp)
        pk_neg = np.minimum(pk_neg, mp)
        pk_v = np.maximum(pk_v, vp * (live_scale_v / max(live_scale_m, 1e-6)))
        pk_r = np.maximum(pk_r, -rp * (live_scale_v / max(live_scale_m, 1e-6)))

    m_live_pos += pk_pos
    m_live_neg += pk_neg
    v_live_max = np.maximum(v_live_max, pk_v)
    r_live_max += pk_r

    m_dead = m_g1 + m_g2
    v_dead = v_g1 + v_g2
    m_uls_sag = safety_factor_gamma0 * (1.2 * m_dead + 1.4 * m_live_pos)
    m_uls_hog = safety_factor_gamma0 * (1.2 * m_dead + 1.4 * m_live_neg)
    m_sls_sag = m_dead + 0.7 * m_live_pos
    m_sls_hog = m_dead + 0.7 * m_live_neg
    v_uls = safety_factor_gamma0 * (1.2 * v_dead + 1.4 * v_live_max)
    r_uls = safety_factor_gamma0 * (1.2 * (r_g1 + r_g2) + 1.4 * r_live_max)

    span_summaries = []
    for s_idx, sp in enumerate(spans):
        sl = slice(s_idx * ne_span, (s_idx + 1) * ne_span + 1)
        span_summaries.append(
            {
                "span_no": s_idx + 1,
                "span_m": round(sp, 3),
                "max_sagging_uls_knm": round(float(np.max(m_uls_sag[sl])), 2),
                "min_hogging_uls_knm": round(float(np.min(m_uls_hog[sl])), 2),
                "max_sagging_sls_knm": round(float(np.max(m_sls_sag[sl])), 2),
                "min_hogging_sls_knm": round(float(np.min(m_sls_hog[sl])), 2),
                "max_shear_uls_kn": round(float(np.max(v_uls[sl])), 2),
            }
        )

    interior_pier_hogging = [
        {
            "support_index": idx,
            "station_x_m": round(xs[sn], 3),
            "hogging_moment_uls_knm": round(float(m_uls_hog[sn]), 2),
            "hogging_moment_sls_knm": round(float(m_sls_hog[sn]), 2),
            "reaction_uls_kn": round(float(r_uls[idx]), 2),
        }
        for idx, sn in enumerate(support_nodes)
    ]

    return {
        "structural_system": "continuous_beam",
        "construction_method": construction_method,
        "spans_m": [round(s, 3) for s in spans],
        "total_length_m": round(sum(spans), 3),
        "impact_factor_mu": round(mu, 4),
        "max_sagging_uls_knm": round(float(np.max(m_uls_sag)), 2),
        "max_hogging_uls_knm": round(float(np.min(m_uls_hog)), 2),
        "max_shear_uls_kn": round(float(np.max(v_uls)), 2),
        "span_summaries": span_summaries,
        "support_envelopes": interior_pier_hogging,
        "stations_x_m": [round(x, 3) for x in xs],
        "envelope_m_uls_sag_knm": [round(float(v), 2) for v in m_uls_sag],
        "envelope_m_uls_hog_knm": [round(float(v), 2) for v in m_uls_hog],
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
    """Compute curved/skewed bridge stakeout coordinates, arc girder lengths, and skew/centrifugal factors."""
    if not (0.0 <= abs(skew_angle_deg) <= 60.0):
        raise ValueError(f"skew_angle_deg must be within [-60, 60], got {skew_angle_deg}")
    skew_rad = math.radians(skew_angle_deg)
    offsets = [(i - 0.5 * (n_girders - 1)) * girder_spacing_m for i in range(n_girders)]

    is_curved = curve_radius_m is not None and abs(curve_radius_m) > 1e-3 and abs(curve_radius_m) < 1e6
    r_val = float(curve_radius_m) if is_curved and curve_radius_m is not None else None
    centrifugal_coeff = (
        min(0.50, (design_speed_kmh**2) / (127.0 * abs(r_val)))
        if r_val is not None
        else 0.0
    )
    superelevation_pct = min(6.0, round(centrifugal_coeff * 28.0, 2)) if r_val is not None else 2.0

    support_stations: list[float] = [start_station_m]
    for s in spans_m:
        support_stations.append(support_stations[-1] + float(s))

    pier_stakeout: list[dict[str, Any]] = []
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
        for g_idx, off in enumerate(offsets):
            dist_along_skew = off / max(math.cos(skew_rad), 0.25)
            bx = cx + dist_along_skew * math.cos(pier_axis_rad)
            by = cy + dist_along_skew * math.sin(pier_axis_rad)
            bearings.append(
                {
                    "girder_no": g_idx + 1,
                    "transverse_offset_m": round(off, 3),
                    "x_m": round(bx, 3),
                    "y_m": round(by, 3),
                }
            )
        pier_stakeout.append(
            {
                "support_no": sup_i,
                "station_m": round(st, 3),
                "center_x_m": round(cx, 3),
                "center_y_m": round(cy, 3),
                "tangent_azimuth_deg": round(tangent_az_deg, 3),
                "pier_axis_azimuth_deg": round(math.degrees(pier_axis_rad), 3),
                "bearings": bearings,
            }
        )

    girder_arc_lengths: list[dict[str, Any]] = []
    for s_idx, sp in enumerate(spans_m):
        theta_span = (sp / r_val) if r_val is not None else 0.0
        lengths = []
        for g_idx, off in enumerate(offsets):
            # Inner/outer arc chord/arc length + skew differential zeroed on parallel skew piers
            arc_len = sp * (1.0 - off / r_val) if r_val is not None else sp
            lengths.append({"girder_no": g_idx + 1, "arc_length_m": round(arc_len, 3), "delta_mm": round((arc_len - sp) * 1000.0, 1)})
        girder_arc_lengths.append({"span_no": s_idx + 1, "centerline_span_m": round(sp, 3), "central_angle_deg": round(math.degrees(theta_span), 4), "girders": lengths})

    # Skew bending reduction & obtuse-corner reaction/torsion amplification
    cos_a = math.cos(skew_rad)
    sin_a = abs(math.sin(skew_rad))
    skew_moment_factor = round(1.0 - 0.18 * (sin_a**2), 4)
    obtuse_shear_amplification = round(1.0 + 0.42 * sin_a / max(cos_a, 0.5), 4)
    curved_torsion_amplification = round(1.0 + (sum(spans_m) / len(spans_m)) / (3.2 * abs(r_val)), 4) if r_val is not None else 1.0

    return {
        "is_curved": is_curved,
        "curve_radius_m": r_val,
        "skew_angle_deg": round(skew_angle_deg, 2),
        "centrifugal_coeff": round(centrifugal_coeff, 4),
        "recommended_superelevation_pct": superelevation_pct,
        "skew_moment_factor": skew_moment_factor,
        "obtuse_shear_amplification": obtuse_shear_amplification,
        "curved_torsion_amplification": curved_torsion_amplification,
        "pier_stakeout": pier_stakeout,
        "girder_arc_lengths": girder_arc_lengths,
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
) -> dict[str, Any]:
    """Perform JTG/T 2231-01-2020 E1 elastic & E2 plastic-hinge ductility/capacity-shear checks."""
    r_col = 0.5 * column_diameter_m
    area_col = math.pi * r_col * r_col
    i_col = 0.25 * math.pi * (r_col**4)
    i_cracked = 0.55 * i_col  # effective cracked stiffness per JTG/T 2231-01-2020
    ec_kn_m2 = concrete_ec_mpa * 1000.0

    # Longitudinal cantilever stiffness per pier (fixed base, free/pinned bearing top)
    k_pier_kn_m = n_columns * (3.0 * ec_kn_m2 * i_cracked) / max(pier_clear_height_m**3, 0.1)
    pier_self_wt_kn = n_columns * area_col * pier_clear_height_m * 25.0
    eff_weight_kn = tributary_superstructure_weight_kn + 0.35 * pier_self_wt_kn
    mass_ton = eff_weight_kn / 9.81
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

    # Yield & plastic moment capacity per circular RC column
    n_per_col_kn = (tributary_superstructure_weight_kn + pier_self_wt_kn) / n_columns
    as_total_m2 = longitudinal_rebar_ratio * area_col
    m_yield_knm = (0.38 * as_total_m2 * rebar_fy_mpa * 1000.0 + 0.12 * n_per_col_kn) * column_diameter_m
    m_plastic_knm = 1.18 * m_yield_knm

    e1_passed = m_e1_per_col_knm <= m_yield_knm

    # E2 equal-displacement / R-mu-T inelastic displacement demand & plastic hinge ductility
    v_e2_elastic_kn = eff_weight_kn * sa_e2_g
    disp_e2_demand_mm = (
        (v_e2_elastic_kn / k_pier_kn_m) * 1000.0
        if t1_s >= 1.25 * site_tg_s
        else (v_e2_elastic_kn / k_pier_kn_m) * 1000.0 * (1.0 + 0.25 * (1.25 * site_tg_s - t1_s) / site_tg_s)
    )
    disp_yield_mm = ((m_yield_knm * n_columns / pier_clear_height_m) / k_pier_kn_m) * 1000.0
    mu_demand = disp_e2_demand_mm / max(disp_yield_mm, 0.1)

    # Plastic hinge length Lp and ultimate curvature ductility capacity
    lp_m = max(0.08 * pier_clear_height_m + 0.022 * rebar_fy_mpa * 0.028, 0.044 * rebar_fy_mpa * 0.028, 0.40)
    eps_cu = 0.004 + 1.4 * stirrup_volumetric_ratio * rebar_fy_mpa * 0.09 / max(1.3 * concrete_fc_mpa, 5.0)
    phi_y = 2.25 * (rebar_fy_mpa / 200000.0) / column_diameter_m
    phi_u = eps_cu / (0.32 * column_diameter_m)
    disp_u_mm = disp_yield_mm + (phi_u - phi_y) * lp_m * (pier_clear_height_m - 0.5 * lp_m) * 1000.0
    allowable_mu = max(1.0, 1.0 + (disp_u_mm - disp_yield_mm) / (1.8 * max(disp_yield_mm, 0.1)))

    # Capacity-protected shear check Vu0 >= 1.2 * V_plastic
    v_plastic_col_kn = 1.20 * m_plastic_knm / pier_clear_height_m
    v_shear_cap_col_kn = (
        0.10 * concrete_fc_mpa * 1000.0 * (0.8 * area_col)
        + 0.785 * stirrup_volumetric_ratio * rebar_fy_mpa * 1000.0 * area_col
    )
    shear_protection_ratio = v_shear_cap_col_kn / max(v_plastic_col_kn, 1.0)
    e2_passed = (mu_demand <= allowable_mu) and (shear_protection_ratio >= 1.20)

    return {
        "code": "JTG/T 2231-01-2020",
        "status": "passed" if (e1_passed and e2_passed) else "failed",
        "fundamental_period_s": round(t1_s, 4),
        "pier_lateral_stiffness_kn_m": round(k_pier_kn_m, 1),
        "e1_check": {
            "sa_g": round(sa_e1_g, 4),
            "base_shear_kn": round(v_e1_kn, 2),
            "moment_demand_per_col_knm": round(m_e1_per_col_knm, 2),
            "moment_yield_capacity_knm": round(m_yield_knm, 2),
            "top_displacement_mm": round(disp_e1_mm, 2),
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


def audit_3d_tendon_spatial_collision(
    tendons: Sequence[Mapping[str, Any]],
    *,
    beam_length_m: float = 30.0,
    web_width_mm: float = 200.0,
    girder_height_mm: float = 1600.0,
    min_clear_duct_spacing_mm: float = 50.0,
    min_concrete_cover_mm: float = 40.0,
    n_samples: int = 81,
) -> dict[str, Any]:
    """Audit 3D prestressing tendon ducts for spatial duct-to-duct collision and minimum concrete cover.

    Each tendon mapping supports:
      - `id`: str
      - `duct_diameter_mm`: float (default 70.0)
      - `y_end_mm`, `y_mid_mm`: vertical profile heights from soffit (mm)
      - `z_end_mm`, `z_mid_mm`: transverse horizontal offsets from web centerline (mm)
    """
    if len(tendons) < 1:
        raise ValueError("at least 1 tendon profile is required")
    xs_m = np.linspace(0.0, beam_length_m, max(11, int(n_samples)))
    norm_u = (xs_m - 0.5 * beam_length_m) / max(0.5 * beam_length_m, 1e-6)  # [-1, +1]

    sampled: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    min_cover_observed = float("inf")

    for idx, t in enumerate(tendons):
        tid = str(t.get("id", f"N{idx + 1}"))
        d_duct = float(t.get("duct_diameter_mm", 70.0))
        y_end = float(t.get("y_end_mm", 800.0))
        y_mid = float(t.get("y_mid_mm", 160.0))
        z_end = float(t.get("z_end_mm", 0.0))
        z_mid = float(t.get("z_mid_mm", 0.0))

        ys = y_mid + (y_end - y_mid) * (norm_u**2)
        zs = z_mid + (z_end - z_mid) * (norm_u**2)
        sampled.append({"id": tid, "duct_d": d_duct, "ys": ys, "zs": zs})

        # Concrete cover to soffit, top deck, and web side faces
        soffit_clear = float(np.min(ys - 0.5 * d_duct))
        top_clear = float(np.min(girder_height_mm - (ys + 0.5 * d_duct)))
        side_clear = float(np.min(0.5 * web_width_mm - (np.abs(zs) + 0.5 * d_duct)))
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
            center_dist = np.hypot(ti["ys"] - tj["ys"], ti["zs"] - tj["zs"])
            clear_dist = center_dist - 0.5 * (ti["duct_d"] + tj["duct_d"])
            k_min = int(np.argmin(clear_dist))
            min_c = float(clear_dist[k_min])
            req_c = max(min_clear_duct_spacing_mm, 0.5 * (ti["duct_d"] + tj["duct_d"]))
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

    return {
        "status": "passed" if not issues else "failed",
        "tendon_count": len(sampled),
        "min_duct_clear_spacing_mm": None if min_pair_clear == float("inf") else round(min_pair_clear, 2),
        "min_concrete_cover_mm": round(min_cover_observed, 2),
        "governing_pair": worst_pair_info,
        "issues": issues,
    }
