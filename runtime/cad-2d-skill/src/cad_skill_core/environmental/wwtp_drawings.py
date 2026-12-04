"""Parametric Wastewater Treatment Plant (WWTP) Hydraulic & Sludge Elevation CAD Generator.

Generates audited, multi-layer GB/T A3 DXF, SVG, and PNG sheets from any user-supplied
plant capacity, treatment process sequence, design water levels, basin invert levels,
and sludge/recycle lines, accompanied by an automated gravity head-loss & backwater check.
"""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Any

import ezdxf

from cad_skill_core.revision.common import atomic_write_text, sha256_file
from cad_skill_core.revision.preview import preview_file

_FONT_RENDER_LOCK = threading.Lock()


DEFAULT_WWTP_UNITS: list[dict[str, Any]] = [
    {
        "id": "U01",
        "name": "粗格栅及进水提升泵房",
        "water_level_m": -3.20,
        "bottom_level_m": -5.40,
        "width_mm": 34.0,
        "lift_pump": True,
    },
    {
        "id": "U02",
        "name": "细格栅及旋流沉砂池",
        "water_level_m": 4.65,
        "bottom_level_m": 1.80,
        "width_mm": 34.0,
        "lift_pump": False,
    },
    {
        "id": "U03",
        "name": "A2/O生物反应池",
        "water_level_m": 4.15,
        "bottom_level_m": -1.35,
        "width_mm": 54.0,
        "lift_pump": False,
    },
    {
        "id": "U04",
        "name": "幅流式二次沉淀池",
        "water_level_m": 3.55,
        "bottom_level_m": -0.45,
        "width_mm": 42.0,
        "lift_pump": False,
    },
    {
        "id": "U05",
        "name": "高效沉淀及滤布滤池",
        "water_level_m": 2.85,
        "bottom_level_m": -0.65,
        "width_mm": 38.0,
        "lift_pump": False,
    },
    {
        "id": "U06",
        "name": "紫外消毒渠及巴氏计量槽",
        "water_level_m": 2.20,
        "bottom_level_m": 0.60,
        "width_mm": 32.0,
        "lift_pump": False,
    },
]

DEFAULT_SLUDGE_UNITS: list[dict[str, Any]] = [
    {"id": "S01", "name": "回流及剩余污泥泵房", "elevation_m": -1.20},
    {"id": "S02", "name": "重力污泥浓缩池", "elevation_m": 2.60},
    {"id": "S03", "name": "储泥池及离心脱水机房", "elevation_m": 0.00},
]


def audit_wwtp_hydraulics(spec: Mapping[str, Any]) -> dict[str, Any]:
    """Verify gravity hydraulic grade line drops and outlet flood clearance."""
    units = list(spec.get("units") or DEFAULT_WWTP_UNITS)
    flood_m = float(spec.get("receiving_flood_level_m", 1.10))
    issues: list[dict[str, Any]] = []
    head_drops: list[dict[str, Any]] = []

    for idx in range(len(units) - 1):
        u_cur = units[idx]
        u_nxt = units[idx + 1]
        wl_cur = float(u_cur["water_level_m"])
        wl_nxt = float(u_nxt["water_level_m"])
        is_pumped = bool(u_cur.get("lift_pump", False))
        delta = round(wl_cur - wl_nxt, 3)
        head_drops.append(
            {
                "from_id": str(u_cur["id"]),
                "to_id": str(u_nxt["id"]),
                "mode": "pumped_lift" if is_pumped else "gravity",
                "head_change_m": round(wl_nxt - wl_cur, 3) if is_pumped else delta,
            }
        )
        if not is_pumped and wl_nxt >= wl_cur - 1e-4:
            issues.append(
                {
                    "code": "HYDRAULIC_BACKFLOW_ERROR",
                    "severity": "error",
                    "message_zh": (
                        f"重力流雍水倒坡：{u_cur['name']} ({wl_cur:+.2f}m) → {u_nxt['name']} ({wl_nxt:+.2f}m) 水位未下降！"
                    ),
                }
            )

    for u in units:
        if float(u["bottom_level_m"]) >= float(u["water_level_m"]):
            issues.append(
                {
                    "code": "INVALID_BASIN_DEPTH",
                    "severity": "error",
                    "message_zh": f"{u['name']} 池底标高 ({u['bottom_level_m']:+.2f}m) 不低于设计水位 ({u['water_level_m']:+.2f}m)！",
                }
            )

    if units:
        out_wl = float(units[-1]["water_level_m"])
        if out_wl < flood_m:
            issues.append(
                {
                    "code": "OUTLET_BELOW_FLOOD_LEVEL",
                    "severity": "warning",
                    "message_zh": (
                        f"尾水出水标高 ({out_wl:+.2f}m) 低于受纳水体设计洪水位 ({flood_m:+.2f}m)，需设防倒灌拍门或事故提升泵。"
                    ),
                }
            )

    query_blob = " ".join(
        str(spec.get(k) or "")
        for k in ("query", "question", "preference_note", "notes", "remarks", "description", "problem", "scenario")
    )
    needs_dynamic_model = bool(
        re.search(
            r"(?:暴雨|雨峰|顶托.*溢流|哪个节点先溢流|先溢流|内涝|非恒定流|时变流量|降雨过程线|\bswmm\b|\bstorm\s+surge\b|\boverflow\b|\bhydrograph\b)",
            query_blob,
            re.IGNORECASE,
        )
    )
    if needs_dynamic_model:
        issues.append(
            {
                "code": "DYNAMIC_HYDRAULIC_MODEL_REQUIRED",
                "severity": "warning",
                "message_zh": (
                    "当前模块仅核验给定设计水位下的稳态重力段落差与尾水防洪超高；"
                    "针对暴雨顶托、管网时变流量与上游节点溢流先后顺序，请提供降雨过程线与管段断面并调用 EPA SWMM 等非恒定流水动力模型。"
                ),
            }
        )

    has_err = any(i["severity"] == "error" for i in issues)
    total_gravity_loss = round(
        sum(d["head_change_m"] for d in head_drops if d["mode"] == "gravity"),
        3,
    )
    steady_status = "failed" if has_err else "passed"
    coverage_status = "requires_external_dynamic_model" if needs_dynamic_model else "covered"
    return {
        "status": steady_status,
        "steady_state_status": steady_status,
        "analysis_coverage_status": coverage_status,
        "requested_analysis_covered": not needs_dynamic_model,
        "unit_count": len(units),
        "total_gravity_head_loss_m": total_gravity_loss,
        "receiving_flood_level_m": flood_m,
        "outlet_freeboard_m": round(float(units[-1]["water_level_m"]) - flood_m, 3) if units else 0.0,
        "needs_external_dynamic_model": needs_dynamic_model,
        "analysis_scope": {
            "model_type": "steady_state_profile_check",
            "checked_items": [
                "相邻重力流构筑物设计水位正跌落 (Δh > 0)",
                "各池池底标高低于设计水位",
                "尾水出水标高相对受纳水体设计洪水位超高",
            ],
            "not_simulated_requires_dynamic_swmm": [
                "暴雨降雨过程线与厂外管网时变流量演进",
                "洪峰顶托下进厂干管回水传播与上游先溢流节点判定（需 EPA SWMM 等动态水力模型）",
            ],
        },
        "head_drops": head_drops,
        "issues": issues,
    }


def _format_elev_mark_text(elev_m: float, decimals: int | None = None) -> str:
    if decimals is not None:
        d = max(1, min(3, int(decimals)))
        if abs(elev_m) < 1e-4:
            return f"±0.{'0' * d}"
        return f"{elev_m:+.{d}f}"
    # Default compact representation (preserves natural significant digits without fixed zero-padding)
    if abs(elev_m) < 1e-4:
        return "±0.0"
    rounded = round(float(elev_m), 3)
    s = f"{rounded:+.3f}".rstrip("0")
    if s.endswith("."):
        s += "0"
    return s


def _draw_water_level_tick(
    msp: Any,
    x: float,
    y: float,
    elev_m: float,
    layer: str = "ELEV_MARK",
    *,
    decimals: int | None = None,
) -> None:
    """Draw GB/T inverted triangle water-level mark + formatted elevation text."""
    h = 2.6
    msp.add_lwpolyline(
        [(x, y), (x - 1.6, y + h), (x + 1.6, y + h), (x, y)],
        close=True,
        dxfattribs={"layer": layer},
    )
    msp.add_line((x - 2.2, y + h), (x + 8.5, y + h), dxfattribs={"layer": layer})
    txt = _format_elev_mark_text(elev_m, decimals)
    msp.add_text(
        txt,
        dxfattribs={"layer": "TEXT", "height": 2.3, "style": "ENV_TXT"},
    ).set_placement((x + 1.9, y + h + 0.7))


def generate_wwtp_hydraulic_bundle(
    spec: Mapping[str, Any] | None = None,
    output_dir: Path | str = Path("output/wwtp"),
    *,
    stem: str = "wwtp_hydraulic_elevation",
    preference_memory_path: Path | str | None = None,
    render_lock: Any | None = None,
) -> dict[str, Any]:
    """Generate a parametric A3 WWTP hydraulic & sludge elevation sheet (.dxf/.svg/.png) + hydraulic audit."""
    from cad_skill_core.standards.preference_memory import resolve_wwtp_preferences

    cfg = dict(spec or {})
    pref_res = resolve_wwtp_preferences(cfg, memory_path=preference_memory_path)
    wl_decimals: int | None = pref_res["water_level_decimals"]
    out_dir = Path(output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    title = str(cfg.get("title") or "2.5×10⁴ m³/d 城市污水处理厂水力及污泥流程高程布置图")
    drawing_no = str(cfg.get("drawing_no") or "ENV-HYD-01")
    capacity_m3_d = float(cfg.get("capacity_m3_d", 25000.0))
    process_type = str(cfg.get("process_type") or "A2/O生化 + 高效沉淀滤池 + 紫外消毒")
    ground_m = float(cfg.get("ground_elevation_m", 0.0))
    flood_m = float(cfg.get("receiving_flood_level_m", 1.10))
    units = [dict(u) for u in (cfg.get("units") or DEFAULT_WWTP_UNITS)]
    sludge_units = [dict(s) for s in (cfg.get("sludge_units") or DEFAULT_SLUDGE_UNITS)]

    hyd_audit = audit_wwtp_hydraulics(cfg)
    result_status = hyd_audit["status"]
    if result_status == "passed" and hyd_audit["needs_external_dynamic_model"]:
        result_status = "pending_confirmation"

    doc = ezdxf.new("R2018", setup=True)
    doc.units = 4
    doc.header["$INSUNITS"] = 4

    if "ENV_TXT" not in doc.styles:
        doc.styles.add("ENV_TXT", font="msyh.ttc")

    layer_defs = [
        ("BORDER", 7, 50, "CONTINUOUS"),
        ("TITLE", 7, 35, "CONTINUOUS"),
        ("GROUND", 8, 35, "DASHED"),
        ("TANK_OUTLINE", 7, 50, "CONTINUOUS"),
        ("TANK_HATCH", 9, 18, "CONTINUOUS"),
        ("WATER_LINE", 4, 50, "CONTINUOUS"),
        ("SLUDGE_LINE", 30, 35, "DASHED"),
        ("ELEV_MARK", 3, 25, "CONTINUOUS"),
        ("DIM", 2, 25, "CONTINUOUS"),
        ("TEXT", 7, 25, "CONTINUOUS"),
    ]
    for lname, col, lw, ltype in layer_defs:
        if lname not in doc.layers:
            doc.layers.add(lname, color=col, lineweight=lw, linetype=ltype if ltype in doc.linetypes else "CONTINUOUS")

    msp = doc.modelspace()

    # 1. A3 Landscape Sheet Border (420 x 297 mm, inner frame [25, 10] -> [410, 287])
    msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True, dxfattribs={"layer": "BORDER"})
    msp.add_lwpolyline([(25, 10), (410, 10), (410, 287), (25, 287)], close=True, dxfattribs={"layer": "BORDER"})

    # Sheet Header Banner
    msp.add_text(
        title,
        dxfattribs={"layer": "TITLE", "height": 5.0, "style": "ENV_TXT"},
    ).set_placement((42.0, 276.0))
    msp.add_text(
        f"设计规模: {capacity_m3_d:g} m3/d  |  主体工艺: {process_type}  |  竖向高程单位: m，平面示意无比例",
        dxfattribs={"layer": "TEXT", "height": 2.6, "style": "ENV_TXT"},
    ).set_placement((42.0, 269.5))

    # 2. Elevation Coordinate Mapping: [-6.5m, +6.0m] -> Y in [108, 252] (1m = 11.5 mm)
    y_zero = 182.0 - ground_m * 11.5

    def elev_to_y(e_m: float) -> float:
        return y_zero + (e_m - ground_m) * 11.5

    # Left Elevation Ruler (X = 36)
    rx = 38.0
    msp.add_line((rx, elev_to_y(-6.0)), (rx, elev_to_y(6.0)), dxfattribs={"layer": "ELEV_MARK"})
    for em in range(-6, 7, 2):
        yy = elev_to_y(float(em))
        msp.add_line((rx - 2.0, yy), (rx + 1.5, yy), dxfattribs={"layer": "ELEV_MARK"})
        msp.add_text(
            f"{em:+d}.00" if em != 0 else "±0.00",
            dxfattribs={"layer": "TEXT", "height": 2.2, "style": "ENV_TXT"},
        ).set_placement((27.0, yy - 1.0))

    # Design Ground Line
    gy = elev_to_y(ground_m)
    msp.add_line((42.0, gy), (398.0, gy), dxfattribs={"layer": "GROUND"})
    _draw_water_level_tick(msp, 45.0, gy, ground_m, decimals=wl_decimals)
    msp.add_text("设计地面标高", dxfattribs={"layer": "TEXT", "height": 2.3, "style": "ENV_TXT"}).set_placement((45.0, gy - 4.2))

    # 3. Position & Draw Main Water-Line Treatment Units Horizontally in [58, 368]
    n_u = max(1, len(units))
    avail_w = 304.0
    raw_widths = [float(u.get("width_mm", 38.0)) for u in units]
    gap_mm = max(10.0, (avail_w - sum(raw_widths)) / max(1, n_u))
    scale_x = min(1.0, (avail_w - gap_mm * (n_u - 1)) / max(1.0, sum(raw_widths)))

    x_cur = 58.0
    unit_ports: list[dict[str, float]] = []
    wall_t = 1.6

    for u in units:
        w = max(24.0, float(u.get("width_mm", 38.0)) * scale_x)
        wl_m = float(u["water_level_m"])
        bl_m = float(u["bottom_level_m"])
        top_m = wl_m + float(u.get("freeboard_m", 0.55))

        y_wl = elev_to_y(wl_m)
        y_bl = elev_to_y(bl_m)
        y_top = elev_to_y(top_m)
        y_slab_bot = y_bl - 2.2

        # Outer & inner basin concrete U-section
        u_poly = [
            (x_cur, y_top),
            (x_cur, y_slab_bot),
            (x_cur + w, y_slab_bot),
            (x_cur + w, y_top),
            (x_cur + w - wall_t, y_top),
            (x_cur + w - wall_t, y_bl),
            (x_cur + wall_t, y_bl),
            (x_cur + wall_t, y_top),
        ]
        msp.add_lwpolyline(u_poly, close=True, dxfattribs={"layer": "TANK_OUTLINE"})
        hatch = msp.add_hatch(color=9, dxfattribs={"layer": "TANK_HATCH"})
        hatch.set_pattern_fill("ANSI31", scale=0.8)
        hatch.paths.add_polyline_path(u_poly, is_closed=True)

        # Internal water surface line + water-level mark + bottom invert text
        msp.add_line((x_cur + wall_t, y_wl), (x_cur + w - wall_t, y_wl), dxfattribs={"layer": "WATER_LINE"})
        _draw_water_level_tick(msp, x_cur + w * 0.36, y_wl, wl_m, decimals=wl_decimals)

        msp.add_text(
            f"{u['id']} {u['name']}",
            dxfattribs={"layer": "TEXT", "height": 2.5, "style": "ENV_TXT"},
        ).set_placement((x_cur, y_top + 7.2))
        msp.add_text(
            f"池底 {bl_m:+.2f}m",
            dxfattribs={"layer": "DIM", "height": 2.1, "style": "ENV_TXT"},
        ).set_placement((x_cur + 1.5, y_slab_bot - 4.2))

        unit_ports.append(
            {
                "in_x": x_cur,
                "out_x": x_cur + w,
                "mid_x": x_cur + w * 0.5,
                "y_wl": y_wl,
                "y_bl": y_bl,
                "wl_m": wl_m,
                "lift_pump": 1.0 if u.get("lift_pump") else 0.0,
            }
        )
        x_cur += w + gap_mm

    # Connect Main Hydraulic Line Between Adjacent Units + Receiving Water Body
    for i in range(len(unit_ports) - 1):
        p_a = unit_ports[i]
        p_b = unit_ports[i + 1]
        if p_a["lift_pump"] > 0.5:
            mid_px = 0.5 * (p_a["out_x"] + p_b["in_x"])
            msp.add_lwpolyline(
                [
                    (p_a["out_x"], p_a["y_wl"] - 3.0),
                    (mid_px, p_a["y_wl"] - 3.0),
                    (mid_px, p_b["y_wl"] + 2.0),
                    (p_b["in_x"], p_b["y_wl"]),
                ],
                dxfattribs={"layer": "WATER_LINE"},
            )
            msp.add_circle((mid_px, 0.5 * (p_a["y_wl"] + p_b["y_wl"])), 2.6, dxfattribs={"layer": "WATER_LINE"})
            msp.add_text(
                "一次提升",
                dxfattribs={"layer": "TEXT", "height": 2.1, "style": "ENV_TXT"},
            ).set_placement((mid_px + 3.0, 0.5 * (p_a["y_wl"] + p_b["y_wl"])))
        else:
            msp.add_line((p_a["out_x"], p_a["y_wl"]), (p_b["in_x"], p_b["y_wl"]), dxfattribs={"layer": "WATER_LINE"})
            dh = p_a["wl_m"] - p_b["wl_m"]
            msp.add_text(
                f"Δh={dh:.2f}m",
                dxfattribs={"layer": "DIM", "height": 2.0, "style": "ENV_TXT"},
            ).set_placement((0.5 * (p_a["out_x"] + p_b["in_x"]) - 4.0, max(p_a["y_wl"], p_b["y_wl"]) + 1.8))

    # Receiving River Box on Right
    if unit_ports:
        last_p = unit_ports[-1]
        rx0 = min(374.0, last_p["out_x"] + 10.0)
        y_flood = elev_to_y(flood_m)
        msp.add_line((last_p["out_x"], last_p["y_wl"]), (rx0, y_flood + 2.0), dxfattribs={"layer": "WATER_LINE"})
        msp.add_lwpolyline([(rx0, y_flood + 5.0), (rx0, y_flood - 8.0), (402.0, y_flood - 8.0)], dxfattribs={"layer": "TANK_OUTLINE"})
        msp.add_line((rx0, y_flood), (402.0, y_flood), dxfattribs={"layer": "WATER_LINE"})
        _draw_water_level_tick(msp, rx0 + 6.0, y_flood, flood_m, decimals=wl_decimals)
        msp.add_text("受纳水体洪水位", dxfattribs={"layer": "TEXT", "height": 2.2, "style": "ENV_TXT"}).set_placement((rx0 + 2.0, y_flood - 5.0))

    # 4. Lower Sludge Treatment & Supernatant Recycle Strip (Y in [22, 82])
    msp.add_line((35.0, 88.0), (402.0, 88.0), dxfattribs={"layer": "BORDER"})
    msp.add_text(
        "污泥处理及上清液回流工艺线（虚线为污泥/回流管线）",
        dxfattribs={"layer": "TITLE", "height": 2.8, "style": "ENV_TXT"},
    ).set_placement((42.0, 81.5))

    sx = 62.0
    sludge_centers: list[tuple[float, float]] = []
    for s_u in sludge_units:
        bw, bh = 56.0, 22.0
        by = 46.0
        msp.add_lwpolyline(
            [(sx, by), (sx + bw, by), (sx + bw, by + bh), (sx, by + bh)],
            close=True,
            dxfattribs={"layer": "SLUDGE_LINE"},
        )
        msp.add_text(
            f"{s_u['id']} {s_u['name']}",
            dxfattribs={"layer": "TEXT", "height": 2.3, "style": "ENV_TXT"},
        ).set_placement((sx + 3.0, by + 13.0))
        msp.add_text(
            f"标高 {float(s_u.get('elevation_m', 0.0)):+.2f} m",
            dxfattribs={"layer": "DIM", "height": 2.1, "style": "ENV_TXT"},
        ).set_placement((sx + 3.0, by + 5.0))
        sludge_centers.append((sx + bw, by + bh * 0.5))
        if len(sludge_centers) >= 2:
            prev_end_x, prev_cy = sludge_centers[-2]
            msp.add_line((prev_end_x, prev_cy), (sx, by + bh * 0.5), dxfattribs={"layer": "SLUDGE_LINE"})
        sx += bw + 26.0

    # Supernatant recycle line back to U01 inlet pump station
    if sludge_centers and unit_ports:
        last_sx, _ = sludge_centers[-1]
        msp.add_lwpolyline(
            [(last_sx - 28.0, 46.0), (last_sx - 28.0, 32.0), (48.0, 32.0), (48.0, unit_ports[0]["y_bl"])],
            dxfattribs={"layer": "SLUDGE_LINE"},
        )
        msp.add_text(
            "浓缩/脱水滤液回流至粗格栅进水泵房",
            dxfattribs={"layer": "DIM", "height": 2.1, "style": "ENV_TXT"},
        ).set_placement((95.0, 34.0))

    # 5. GB/T Title Block (Bottom-Right [270, 10] -> [410, 46])
    msp.add_lwpolyline([(270, 10), (410, 10), (410, 46), (270, 46)], close=True, dxfattribs={"layer": "TITLE"})
    msp.add_line((270, 22), (410, 22), dxfattribs={"layer": "TITLE"})
    msp.add_line((270, 34), (410, 34), dxfattribs={"layer": "TITLE"})
    msp.add_line((350, 10), (350, 34), dxfattribs={"layer": "TITLE"})
    msp.add_text(title[:22], dxfattribs={"layer": "TITLE", "height": 2.8, "style": "ENV_TXT"}).set_placement((274, 37.5))
    msp.add_text(f"规模: {capacity_m3_d:g} m3/d", dxfattribs={"layer": "TEXT", "height": 2.3, "style": "ENV_TXT"}).set_placement((274, 26.0))
    msp.add_text(f"图号: {drawing_no}", dxfattribs={"layer": "TEXT", "height": 2.3, "style": "ENV_TXT"}).set_placement((353, 26.0))
    msp.add_text(
        f"稳态校核: 总重力水损 {hyd_audit['total_gravity_head_loss_m']:.2f}m ({hyd_audit['status'].upper()})",
        dxfattribs={"layer": "TEXT", "height": 2.1, "style": "ENV_TXT"},
    ).set_placement((274, 14.0))
    if hyd_audit["needs_external_dynamic_model"]:
        msp.add_text("动态工况待建模复核", dxfattribs={"layer": "TEXT", "height": 2.1, "style": "ENV_TXT"}).set_placement((274, 10.8))
    msp.add_text("A3", dxfattribs={"layer": "TEXT", "height": 2.3, "style": "ENV_TXT"}).set_placement((392, 14.0))

    dxf_path = out_dir / f"{stem}.dxf"
    audit_res = doc.audit()
    if audit_res.has_errors:
        raise RuntimeError(f"WWTP DXF audit failed with {len(audit_res.errors)} errors")
    with tempfile.NamedTemporaryFile(
        mode="wb",
        dir=out_dir,
        prefix=f".{stem}-",
        suffix=".dxf",
        delete=False,
    ) as tf_dxf:
        tmp_dxf = Path(tf_dxf.name)
    try:
        doc.saveas(tmp_dxf)
        os.replace(tmp_dxf, dxf_path)
    finally:
        tmp_dxf.unlink(missing_ok=True)

    from cad_skill_core.fonts.style_map import build_auto_style_font_map

    lock = render_lock if render_lock is not None else _FONT_RENDER_LOCK
    font_map = build_auto_style_font_map(dxf_path)
    png_path = out_dir / f"{stem}.png"
    with tempfile.TemporaryDirectory(prefix="cad-wwtp-preview-") as tmp_prev:
        prev_dir = Path(tmp_prev) / "_preview"
        with lock:
            prev = preview_file(dxf_path, prev_dir, font_map=font_map, pdf=False)
        if prev.get("images"):
            src_png = prev_dir / prev["images"][0]
            if src_png.is_file():
                png_bytes = src_png.read_bytes()
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=out_dir,
                    prefix=f".{stem}-",
                    suffix=".png",
                    delete=False,
                ) as tf_png:
                    tmp_png = Path(tf_png.name)
                    tf_png.write(png_bytes)
                    tf_png.flush()
                try:
                    os.replace(tmp_png, png_path)
                finally:
                    tmp_png.unlink(missing_ok=True)

    audit_json_path = out_dir / f"{stem}-hydraulic-audit.json"
    atomic_write_text(
        audit_json_path,
        json.dumps(hyd_audit, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    artifacts = [
        {
            "name": p.name,
            "path": str(p.resolve()),
            "size": p.stat().st_size,
            "sha256": sha256_file(p),
        }
        for p in (dxf_path, png_path, audit_json_path)
        if p.is_file()
    ]
    return {
        "status": result_status,
        "steady_state_status": hyd_audit["steady_state_status"],
        "analysis_coverage_status": hyd_audit["analysis_coverage_status"],
        "requested_analysis_covered": hyd_audit["requested_analysis_covered"],
        "needs_external_dynamic_model": hyd_audit["needs_external_dynamic_model"],
        "title": title,
        "drawing_no": drawing_no,
        "capacity_m3_d": capacity_m3_d,
        "process_type": process_type,
        "hydraulic_audit": hyd_audit,
        "preference_resolution": pref_res,
        "dxf_path": str(dxf_path),
        "preview_png_path": png_path if png_path.is_file() else None,
        "artifacts": artifacts,
    }
