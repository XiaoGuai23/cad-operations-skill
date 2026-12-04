"""WWTP Yard Piping Network Clash Audit, Valve Vault Detail & Coupled Storm-Surge Routing.

Extends steady-state WWTP hydraulic elevation drafting with:
1. Yard piping plan layout (`generate_wwtp_yard_piping_bundle`): treatment tank footprints, gravity/pressure
   yard pipelines, inspection manhole schedule (`J-01..J-N`), slope checks, and 3D crossing vertical clearance
   clash detection (GB 50014 >= 0.15 m clear vertical separation);
2. Standard valve vault plan/section detail (`generate_valve_vault_detail_dxf`);
3. Coupled time-stepping basin routing (`simulate_wwtp_dynamic_storm_routing`) solving dV/dt = Qin(t) - Qout(h, H_tide)
   under storm inflow hydrographs and tidal/flood tailwater surges to pinpoint exact peak water levels and first overflow.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import math
from pathlib import Path
from typing import Any

import ezdxf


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
    perp1 = abs(-(bx1 - ax1) * uy + (by1 - ay1) * ux)
    perp2 = abs(-(bx2 - ax1) * uy + (by2 - ay1) * ux)
    perp_dist = 0.5 * (perp1 + perp2)
    ov_start = max(0.0, min(sb1, sb2))
    ov_end = min(la, max(sb1, sb2))
    ov_len = ov_end - ov_start
    if ov_len <= 0.05:
        return None
    ta_s = max(0.0, min(1.0, ov_start / la))
    ta_e = max(0.0, min(1.0, ov_end / la))
    tb_s = max(0.0, min(1.0, (ov_start - sb1) / (sb2 - sb1)))
    tb_e = max(0.0, min(1.0, (ov_end - sb1) / (sb2 - sb1)))
    s_mid = 0.5 * (ov_start + ov_end)
    return {
        "overlap_length_m": ov_len,
        "perp_dist_m": perp_dist,
        "mid_x_m": ax1 + s_mid * ux,
        "mid_y_m": ay1 + s_mid * uy,
        "ta_start": ta_s,
        "ta_end": ta_e,
        "tb_start": tb_s,
        "tb_end": tb_e,
    }


def audit_yard_piping_clashes(
    pipes: Sequence[Mapping[str, Any]],
    *,
    min_vertical_clearance_m: float = 0.15,
    min_horizontal_clearance_m: float = 0.50,
    min_gravity_slope_permille: float = 1.0,
) -> dict[str, Any]:
    """Check 2D plan crossings and collinear/parallel overlaps for 3D outer-wall clearance (GB 50014) and minimum pipe slopes."""
    issues: list[dict[str, Any]] = []
    crossings: list[dict[str, Any]] = []
    manholes: list[dict[str, Any]] = []
    seen_mh: list[tuple[float, float]] = []

    def _register_mh(xm: float, ym: float, z_inv: float) -> str:
        for idx, (mx, my) in enumerate(seen_mh):
            if math.hypot(xm - mx, ym - my) <= 1.2:
                manholes[idx]["min_invert_m"] = round(min(manholes[idx]["min_invert_m"], z_inv), 3)
                return manholes[idx]["id"]
        mid = f"J-{len(manholes) + 1:02d}"
        seen_mh.append((xm, ym))
        manholes.append({"id": mid, "x_m": round(xm, 2), "y_m": round(ym, 2), "min_invert_m": round(z_inv, 3)})
        return mid

    norm_pipes: list[dict[str, Any]] = []
    for idx, p in enumerate(pipes):
        pid = str(p.get("id", f"P-{idx + 1:02d}"))
        dn_mm = float(p.get("dn_mm", 500.0))
        wall_t_m = max(0.012, 0.08 * (dn_mm / 1000.0))
        outer_d_m = (dn_mm / 1000.0) + 2.0 * wall_t_m
        x1, y1, z1 = float(p["x1_m"]), float(p["y1_m"]), float(p["z1_invert_m"])
        x2, y2, z2 = float(p["x2_m"]), float(p["y2_m"]), float(p["z2_invert_m"])
        horiz_len = math.hypot(x2 - x1, y2 - y1)
        slope_permille = ((z1 - z2) / max(horiz_len, 1e-6)) * 1000.0
        mh_start = _register_mh(x1, y1, z1)
        mh_end = _register_mh(x2, y2, z2)
        if not bool(p.get("pressure_pipe", False)) and slope_permille < min_gravity_slope_permille - 1e-6:
            issues.append(
                {
                    "code": "PIPE_SLOPE_INSUFFICIENT",
                    "pipe_id": pid,
                    "slope_permille": round(slope_permille, 3),
                    "required_permille": round(min_gravity_slope_permille, 3),
                }
            )
        norm_pipes.append(
            {
                "id": pid,
                "system": str(p.get("system", "工艺管道")),
                "dn_mm": dn_mm,
                "outer_d_m": outer_d_m,
                "x1_m": x1,
                "y1_m": y1,
                "z1_invert_m": z1,
                "x2_m": x2,
                "y2_m": y2,
                "z2_invert_m": z2,
                "length_m": round(horiz_len, 2),
                "slope_permille": round(slope_permille, 2),
                "start_mh": mh_start,
                "end_mh": mh_end,
            }
        )

    for i in range(len(norm_pipes)):
        for j in range(i + 1, len(norm_pipes)):
            pa, pb = norm_pipes[i], norm_pipes[j]
            # 1. Check collinear / parallel longitudinal overlap first (must NEVER be skipped by shared endpoint manholes!)
            ov = _segment_collinear_overlap_2d(
                pa["x1_m"], pa["y1_m"], pa["x2_m"], pa["y2_m"],
                pb["x1_m"], pb["y1_m"], pb["x2_m"], pb["y2_m"],
            )
            if ov is not None:
                od_sum_half = 0.5 * (pa["outer_d_m"] + pb["outer_d_m"])
                horiz_wall_clear = ov["perp_dist_m"] - od_sum_half
                # Only evaluate collinear/parallel envelope when pipes overlap horizontally or violate trench clearance
                if horiz_wall_clear < min_horizontal_clearance_m - 1e-6:
                    def _eval_pair_at(ta_v: float, tb_v: float) -> tuple[float, float, float]:
                        za_b = pa["z1_invert_m"] + ta_v * (pa["z2_invert_m"] - pa["z1_invert_m"])
                        za_t = za_b + pa["outer_d_m"]
                        zb_b = pb["z1_invert_m"] + tb_v * (pb["z2_invert_m"] - pb["z1_invert_m"])
                        zb_t = zb_b + pb["outer_d_m"]
                        zc_diff = (za_b + 0.5 * pa["outer_d_m"]) - (zb_b + 0.5 * pb["outer_d_m"])
                        cv = (za_b - zb_t) if za_b >= zb_b else (zb_b - za_t)
                        wall_3d = math.hypot(ov["perp_dist_m"], zc_diff) - od_sum_half
                        return cv, wall_3d, zc_diff

                    cv_s, w3_s, dz_s = _eval_pair_at(ov["ta_start"], ov["tb_start"])
                    cv_e, w3_e, dz_e = _eval_pair_at(ov["ta_end"], ov["tb_end"])
                    if dz_s * dz_e < 0.0:
                        min_cv = -min(pa["outer_d_m"], pb["outer_d_m"])
                        min_w3 = ov["perp_dist_m"] - od_sum_half
                    else:
                        min_cv = min(cv_s, cv_e)
                        min_w3 = min(w3_s, w3_e)

                    # Vertically stacked collinear pipes need >= min_vertical_clearance_m; side-by-side pipes need >= min_horizontal_clearance_m
                    if horiz_wall_clear <= 0.0:
                        req_clear = min_vertical_clearance_m
                        eff_clear = min_cv
                    else:
                        req_clear = min(min_horizontal_clearance_m, min_vertical_clearance_m) if min_cv >= min_vertical_clearance_m - 1e-6 else min_horizontal_clearance_m
                        eff_clear = max(horiz_wall_clear, min_cv)
                    ok_ov = bool(eff_clear >= req_clear - 1e-6 and min_w3 >= min_vertical_clearance_m - 1e-6)
                    rec_ov = {
                        "kind": "collinear_overlap",
                        "pipes": [pa["id"], pb["id"]],
                        "overlap_length_m": round(ov["overlap_length_m"], 3),
                        "horizontal_offset_m": round(ov["perp_dist_m"], 3),
                        "x_m": round(ov["mid_x_m"], 2),
                        "y_m": round(ov["mid_y_m"], 2),
                        "vertical_clear_m": round(min_cv, 3),
                        "outer_wall_clear_m": round(min_w3, 3),
                        "required_clear_m": round(req_clear, 3),
                        "ok": ok_ov,
                    }
                    crossings.append(rec_ov)
                    if not ok_ov:
                        issues.append(
                            {
                                "code": "PIPE_3D_CLASH" if min_w3 <= 0.0 else "PIPE_COLLINEAR_CLEARANCE_LOW",
                                "kind": "collinear_overlap",
                                "pipes": [pa["id"], pb["id"]],
                                "overlap_length_m": round(ov["overlap_length_m"], 3),
                                "x_m": round(ov["mid_x_m"], 2),
                                "y_m": round(ov["mid_y_m"], 2),
                                "vertical_clear_m": round(min_cv, 3),
                                "outer_wall_clear_m": round(min_w3, 3),
                                "required_clear_m": round(req_clear, 3),
                            }
                        )
                continue

            # Shared manhole junction (non-collinear single-vertex meeting) is a deliberate connection, not a mid-pipe crossing clash
            if pa["start_mh"] in (pb["start_mh"], pb["end_mh"]) or pa["end_mh"] in (pb["start_mh"], pb["end_mh"]):
                continue
            hit = _segment_intersection_2d(
                pa["x1_m"], pa["y1_m"], pa["x2_m"], pa["y2_m"],
                pb["x1_m"], pb["y1_m"], pb["x2_m"], pb["y2_m"],
            )
            if hit is None:
                continue
            ix, iy, ta, tb = hit
            za_bot = pa["z1_invert_m"] + ta * (pa["z2_invert_m"] - pa["z1_invert_m"])
            za_top = za_bot + pa["outer_d_m"]
            zb_bot = pb["z1_invert_m"] + tb * (pb["z2_invert_m"] - pb["z1_invert_m"])
            zb_top = zb_bot + pb["outer_d_m"]

            if za_bot >= zb_bot:
                clear_v = za_bot - zb_top
            else:
                clear_v = zb_bot - za_top

            rec = {
                "pipes": [pa["id"], pb["id"]],
                "x_m": round(ix, 2),
                "y_m": round(iy, 2),
                "vertical_clear_m": round(clear_v, 3),
                "required_clear_m": round(min_vertical_clearance_m, 3),
                "ok": bool(clear_v >= min_vertical_clearance_m - 1e-6),
            }
            crossings.append(rec)
            if not rec["ok"]:
                issues.append(
                    {
                        "code": "PIPE_3D_CLASH" if clear_v <= 0.0 else "PIPE_VERTICAL_CLEARANCE_LOW",
                        "pipes": [pa["id"], pb["id"]],
                        "x_m": round(ix, 2),
                        "y_m": round(iy, 2),
                        "vertical_clear_m": round(clear_v, 3),
                        "required_clear_m": round(min_vertical_clearance_m, 3),
                    }
                )

    return {
        "status": "passed" if not issues else "failed",
        "pipe_count": len(norm_pipes),
        "manhole_count": len(manholes),
        "crossing_count": len(crossings),
        "pipes": norm_pipes,
        "manholes": manholes,
        "crossings": crossings,
        "issues": issues,
    }


def generate_wwtp_yard_piping_bundle(
    spec: Mapping[str, Any] | None = None,
    output_dir: Path | str = Path("output/wwtp_yard"),
    *,
    stem: str = "wwtp_yard_piping",
) -> dict[str, Any]:
    """Generate an audited A3 WWTP yard piping plan DXF + manhole coordinate/invert schedule + clash report."""
    cfg = dict(spec or {})
    out_dir = Path(output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    tanks = list(cfg.get("tanks") or DEFAULT_YARD_TANKS)
    pipes = list(cfg.get("pipes") or DEFAULT_YARD_PIPES)
    min_clear = float(cfg.get("min_vertical_clearance_m", 0.15))

    clash_audit = audit_yard_piping_clashes(pipes, min_vertical_clearance_m=min_clear)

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

    # Map site [0..245m, 0..105m] into sheet [35..285mm, 65..265mm]
    def _to_sheet(xm: float, ym: float) -> tuple[float, float]:
        return 35.0 + xm * 1.0, 65.0 + ym * 1.8

    for t in tanks:
        tx, ty = _to_sheet(float(t["x_m"]), float(t["y_m"]))
        tw, th = float(t["w_m"]) * 1.0, float(t["h_m"]) * 1.8
        msp.add_lwpolyline([(tx, ty), (tx + tw, ty), (tx + tw, ty + th), (tx, ty + th), (tx, ty)], dxfattribs={"layer": "TANK"})
        msp.add_text(str(t["name"]), dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 2.6}).set_placement((tx + 1.5, ty + 0.45 * th))

    for p in clash_audit["pipes"]:
        sx1, sy1 = _to_sheet(p["x1_m"], p["y1_m"])
        sx2, sy2 = _to_sheet(p["x2_m"], p["y2_m"])
        pl = "PIPE_SLUDGE" if "污泥" in p["system"] or "SL" in p["id"] else "PIPE_WW"
        msp.add_line((sx1, sy1), (sx2, sy2), dxfattribs={"layer": pl})
        mx, my = 0.5 * (sx1 + sx2), 0.5 * (sy1 + sy2)
        msp.add_text(f"{p['id']} DN{int(p['dn_mm'])} i={p['slope_permille']}‰", dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 2.2}).set_placement((mx - 8.0, my + 2.0))

    for mh in clash_audit["manholes"]:
        mx, my = _to_sheet(mh["x_m"], mh["y_m"])
        msp.add_circle((mx, my), 1.8, dxfattribs={"layer": "MANHOLE"})
        msp.add_text(mh["id"], dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 2.3}).set_placement((mx + 2.2, my + 1.5))

    # Right-hand Manhole Coordinate & Invert Schedule
    bx, by, bw, rh = 295.0, 72.0, 108.0, 9.5
    rows = clash_audit["manholes"][:16]
    bh = (len(rows) + 1) * rh
    msp.add_text("检查井坐标与管底标高表", dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 3.2}).set_placement((bx + 18.0, by + bh + 3.0))
    msp.add_lwpolyline([(bx, by), (bx + bw, by), (bx + bw, by + bh), (bx, by + bh), (bx, by)], dxfattribs={"layer": "SCHEDULE"})
    for idx, mh in enumerate(rows):
        ry = by + bh - (idx + 2) * rh
        msp.add_line((bx, ry + rh), (bx + bw, ry + rh), dxfattribs={"layer": "SCHEDULE"})
        msp.add_text(
            f"{mh['id']}   X={mh['x_m']:.1f}   Y={mh['y_m']:.1f}   Z底={mh['min_invert_m']:.2f}m",
            dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 2.2},
        ).set_placement((bx + 2.5, ry + 3.0))

    title = str(cfg.get("title", "污水处理厂厂区总平管综布置图"))
    drawing_no = str(cfg.get("drawing_no", "ENV-YARD-01"))
    msp.add_lwpolyline([(270, 10), (410, 10), (410, 46), (270, 46), (270, 10)], dxfattribs={"layer": "FRAME"})
    msp.add_text(title, dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 3.4}).set_placement((275, 30))
    msp.add_text(f"图号: {drawing_no}   管综净距核验: {clash_audit['status']}", dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 2.6}).set_placement((275, 16))

    dxf_path = out_dir / f"{stem}.dxf"
    audit_path = out_dir / f"{stem}-clash-audit.json"
    doc.saveas(dxf_path)
    audit_path.write_text(json.dumps(clash_audit, ensure_ascii=False, indent=2), encoding="utf-8")
    reopened = ezdxf.readfile(dxf_path)
    auditor = reopened.audit()

    return {
        "status": clash_audit["status"] if len(auditor.errors) == 0 else "failed",
        "title": title,
        "drawing_no": drawing_no,
        "dxf_path": str(dxf_path),
        "clash_audit_path": str(audit_path),
        "clash_audit": clash_audit,
        "audit_error_count": len(auditor.errors),
    }


def generate_valve_vault_detail_dxf(
    output_dxf: Path | str,
    *,
    dn_mm: int = 600,
    valve_type: str = "法兰偏心半球阀",
    drawing_no: str = "ENV-VV-01",
) -> dict[str, Any]:
    """Generate a reopenable A3 DXF of a standard reinforced-concrete valve vault plan & section detail."""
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

    clear_L = round(max(2200.0, 2.8 * dn_mm + 900.0))
    clear_W = round(max(1800.0, 2.2 * dn_mm + 800.0))
    wall_t = 250.0
    scale = 0.04  # 1:25 on A3

    # Plan view (left)
    px, py = 65.0, 125.0
    pw, ph = clear_L * scale, clear_W * scale
    wt = wall_t * scale
    msp.add_lwpolyline([(px - wt, py - wt), (px + pw + wt, py - wt), (px + pw + wt, py + ph + wt), (px - wt, py + ph + wt), (px - wt, py - wt)], dxfattribs={"layer": "WALL"})
    msp.add_lwpolyline([(px, py), (px + pw, py), (px + pw, py + ph), (px, py + ph), (px, py)], dxfattribs={"layer": "WALL"})
    cy = py + 0.5 * ph
    msp.add_line((px - 22.0, cy), (px + pw + 22.0, cy), dxfattribs={"layer": "PIPE"})
    # Bow-tie valve + dismantling joint symbol
    vx = px + 0.42 * pw
    msp.add_lwpolyline([(vx - 10, cy - 7), (vx + 10, cy + 7), (vx + 10, cy - 7), (vx - 10, cy + 7), (vx - 10, cy - 7)], dxfattribs={"layer": "VALVE"})
    msp.add_circle((px + 0.82 * pw, py + 0.22 * ph), 5.0, dxfattribs={"layer": "WALL"})  # Sump pit
    msp.add_circle((px + 0.20 * pw, py + 0.78 * ph), 14.0 * scale * 25.0 * 0.4, dxfattribs={"layer": "WALL"})  # Manhole cover Ø700
    msp.add_text(f"1-1 平面图 (内净 {clear_L:.0f}×{clear_W:.0f}mm)", dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 3.2}).set_placement((px, py - 22.0))

    # Section view (right)
    sx, sy = 235.0, 115.0
    sh = (dn_mm + 1650.0) * scale
    msp.add_lwpolyline([(sx - wt, sy - wt), (sx + pw + wt, sy - wt), (sx + pw + wt, sy + sh + wt), (sx - wt, sy + sh + wt), (sx - wt, sy - wt)], dxfattribs={"layer": "WALL"})
    msp.add_lwpolyline([(sx, sy), (sx + pw, sy), (sx + pw, sy + sh), (sx, sy + sh), (sx, sy)], dxfattribs={"layer": "WALL"})
    pcy = sy + (650.0 + 0.5 * dn_mm) * scale
    msp.add_line((sx - 20.0, pcy), (sx + pw + 20.0, pcy), dxfattribs={"layer": "PIPE"})
    svx = sx + 0.42 * pw
    msp.add_lwpolyline([(svx - 10, pcy - 7), (svx + 10, pcy + 7), (svx + 10, pcy - 7), (svx - 10, pcy + 7), (svx - 10, pcy - 7)], dxfattribs={"layer": "VALVE"})
    msp.add_line((svx, pcy), (svx, sy + sh - 6.0), dxfattribs={"layer": "VALVE"})
    msp.add_text(f"A-A 剖面图 (DN{dn_mm} {valve_type}+刚性防水套管+伸缩器)", dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 3.0}).set_placement((sx - 8.0, sy - 22.0))

    msp.add_lwpolyline([(270, 10), (410, 10), (410, 46), (270, 46), (270, 10)], dxfattribs={"layer": "FRAME"})
    msp.add_text(f"DN{dn_mm} 标准阀门井平剖面大样图", dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 3.4}).set_placement((275, 30))
    msp.add_text(f"图号: {drawing_no}   比例: 1:25", dxfattribs={"layer": "TEXT", "style": "ENV_ZH", "height": 2.7}).set_placement((275, 16))

    doc.saveas(out_path)
    reopened = ezdxf.readfile(out_path)
    auditor = reopened.audit()
    return {
        "status": "passed" if len(auditor.errors) == 0 else "failed",
        "dxf_path": str(out_path),
        "dn_mm": dn_mm,
        "clear_length_mm": clear_L,
        "clear_width_mm": clear_W,
        "audit_error_count": len(auditor.errors),
    }


def simulate_wwtp_dynamic_storm_routing(spec: Mapping[str, Any]) -> dict[str, Any]:
    """Run coupled level-pool / weir-submergence time-stepping dynamic storm routing across treatment basins.

    Solves dV_i/dt = Q_in,i(t) - Q_out,i(h_i, h_{i+1}) with downstream receiving flood/tide stage H_tide(t).
    """
    dt_min = float(spec.get("time_step_min", 5.0))
    dt_s = max(10.0, dt_min * 60.0)
    inflow_series = [float(q) for q in (spec.get("inflow_m3_s") or [0.30, 0.48, 0.85, 1.05, 0.92, 0.65, 0.40, 0.32])]
    n_steps = len(inflow_series)
    tide_raw = spec.get("receiving_stage_m")
    if isinstance(tide_raw, Sequence) and not isinstance(tide_raw, (str, bytes)):
        tide_series = [float(v) for v in tide_raw]
        while len(tide_series) < n_steps:
            tide_series.append(tide_series[-1])
    else:
        base_flood = float(spec.get("receiving_flood_level_m", 1.10))
        tide_series = [base_flood] * n_steps

    raw_basins = list(
        spec.get("basins")
        or [
            {"id": "U02", "name": "旋流沉砂池", "area_m2": 120.0, "weir_crest_m": 4.20, "top_wall_m": 5.05, "weir_width_m": 3.2},
            {"id": "U03", "name": "AAO生物池", "area_m2": 1450.0, "weir_crest_m": 3.65, "top_wall_m": 4.45, "weir_width_m": 6.5},
            {"id": "U04", "name": "二沉池", "area_m2": 920.0, "weir_crest_m": 2.95, "top_wall_m": 3.65, "weir_width_m": 8.0},
            {"id": "U06", "name": "紫外消毒渠", "area_m2": 160.0, "weir_crest_m": 1.75, "top_wall_m": 2.45, "weir_width_m": 3.0},
        ]
    )

    n_b = len(raw_basins)
    levels = [float(b.get("initial_level_m", float(b["weir_crest_m"]) + 0.12)) for b in raw_basins]
    peak_levels = list(levels)
    overflow_vols = [0.0] * n_b
    first_overflow: dict[str, Any] | None = None

    sub_steps = max(4, int(math.ceil(dt_s / 15.0)))
    sub_dt = dt_s / sub_steps

    for step_k in range(n_steps):
        q_plant_in = inflow_series[step_k]
        h_tail = tide_series[step_k]
        for s in range(sub_steps):
            t_elapsed_min = (step_k * dt_s + (s + 1) * sub_dt) / 60.0
            q_up = q_plant_in
            new_levels = list(levels)
            for i, b in enumerate(raw_basins):
                area = max(10.0, float(b["area_m2"]))
                crest = float(b["weir_crest_m"])
                top_w = float(b["top_wall_m"])
                b_weir = max(0.5, float(b.get("weir_width_m", 3.5)))
                hi = levels[i]
                h_down = levels[i + 1] if i + 1 < n_b else h_tail

                head = max(0.0, hi - crest)
                if head <= 1e-6:
                    q_out = 0.0
                else:
                    q_free = 1.70 * b_weir * (head**1.5)
                    # Villemonte drowned-weir submergence reduction if tailwater rises above weir crest
                    if h_down > crest and hi > h_down:
                        sub_ratio = min(0.999, max(0.0, (h_down - crest) / head))
                        q_out = q_free * ((1.0 - (sub_ratio**1.5)) ** 0.385)
                    elif h_down >= hi:
                        q_out = 0.0
                    else:
                        q_out = q_free

                hi_next = hi + ((q_up - q_out) * sub_dt) / area
                if hi_next > top_w:
                    ov_vol = (hi_next - top_w) * area
                    overflow_vols[i] += ov_vol
                    if first_overflow is None:
                        first_overflow = {
                            "basin_id": str(b["id"]),
                            "basin_name": str(b["name"]),
                            "time_min": round(t_elapsed_min, 2),
                            "water_level_m": round(hi_next, 3),
                            "top_wall_m": round(top_w, 3),
                        }
                    hi_next = top_w
                new_levels[i] = hi_next
                peak_levels[i] = max(peak_levels[i], hi_next)
                q_up = q_out
            levels = new_levels

    basin_results = []
    for i, b in enumerate(raw_basins):
        top_w = float(b["top_wall_m"])
        min_fb = top_w - peak_levels[i]
        basin_results.append(
            {
                "id": str(b["id"]),
                "name": str(b["name"]),
                "peak_water_level_m": round(peak_levels[i], 3),
                "top_wall_m": round(top_w, 3),
                "min_freeboard_m": round(min_fb, 3),
                "overflow_volume_m3": round(overflow_vols[i], 2),
                "overflowed": overflow_vols[i] > 1e-6,
            }
        )

    return {
        "model": "coupled_level_pool_villemonte_routing",
        "status": "passed" if first_overflow is None else "overflow_detected",
        "time_step_min": dt_min,
        "peak_inflow_m3_s": round(max(inflow_series), 3),
        "peak_receiving_stage_m": round(max(tide_series), 3),
        "first_overflow": first_overflow,
        "basins": basin_results,
    }
