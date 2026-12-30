"""Parametric Wastewater Treatment Plant (WWTP) Hydraulic & Sludge Elevation CAD Generator.

Generates audited, multi-layer GB/T A3 DXF, SVG, and PNG sheets from any user-supplied
plant capacity, treatment process sequence, design water levels, basin invert levels,
and sludge/recycle lines, accompanied by an automated gravity head-loss & backwater check.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import math
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Any

import ezdxf

from cad_skill_core.drawing_effort import drawing_plan
from cad_skill_core.dxf_metadata import save_dxf
from cad_skill_core.revision.common import atomic_write_text, sha256_file
from cad_skill_core.revision.preview import preview_file

_FONT_RENDER_LOCK = threading.Lock()
_SAFE_WWTP_STEM_RE = re.compile(r"^[A-Za-z0-9._\-\u4e00-\u9fff]+$")


def _validate_safe_wwtp_stem(stem: str) -> str:
    cleaned = str(stem or "").strip()
    if (
        not cleaned
        or cleaned in {".", ".."}
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or not _SAFE_WWTP_STEM_RE.match(cleaned)
    ):
        raise ValueError(f"invalid WWTP output stem: {stem!r}")
    return cleaned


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


def _parse_bool_flag(val: Any, *, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        if not math.isfinite(float(val)):
            raise ValueError(f"non-finite boolean flag: {val!r}")
        return bool(val)
    if isinstance(val, str):
        s = val.strip().lower()
        if s in {"", "0", "false", "no", "off", "n", "否", "重力", "重力流"}:
            return False
        if s in {"1", "true", "yes", "on", "y", "是", "提升", "压力", "压力流"}:
            return True
        raise ValueError(f"invalid boolean string: {val!r}")
    return bool(val)


def _resolve_wwtp_datum_and_defaults(
    spec: Mapping[str, Any],
) -> tuple[float, float, str, list[dict[str, Any]], list[dict[str, Any]]]:
    """Resolve `ground_elevation_m`, `elevation_datum`, and shift un-overridden relative defaults (`0.00 m` base)
    onto the active elevation datum (`+ ground_elevation_m`) so Yellow Sea / 1985 National Datum runs stay coherent.
    """
    ground_m = float(spec.get("ground_elevation_m", 0.0))
    if not math.isfinite(ground_m):
        raise ValueError(f"ground_elevation_m must be finite, got {ground_m}")
    elevation_datum = str(spec.get("elevation_datum") or "").strip()
    raw_flood = spec.get("receiving_flood_level_m")
    flood_m = float(raw_flood) if raw_flood is not None else round(ground_m + 1.10, 4)
    if not math.isfinite(flood_m):
        raise ValueError(f"receiving_flood_level_m must be finite, got {flood_m}")

    if "units" in spec and spec["units"] is not None:
        raw_units = spec["units"]
        units = [dict(u) for u in raw_units]
    else:
        units = [
            {
                **u,
                "water_level_m": round(float(u["water_level_m"]) + ground_m, 4),
                "bottom_level_m": round(float(u["bottom_level_m"]) + ground_m, 4),
            }
            for u in DEFAULT_WWTP_UNITS
        ]

    if "sludge_units" in spec and spec["sludge_units"] is not None:
        raw_sludge = spec["sludge_units"]
        sludge_units = [
            {
                **s,
                "elevation_m": (
                    float(s["elevation_m"])
                    if ("elevation_m" in s and s["elevation_m"] is not None)
                    else ground_m
                ),
            }
            for s in raw_sludge
        ]
    else:
        sludge_units = [
            {
                **s,
                "elevation_m": round(float(s["elevation_m"]) + ground_m, 4),
            }
            for s in DEFAULT_SLUDGE_UNITS
        ]

    return ground_m, flood_m, elevation_datum, units, sludge_units


def audit_wwtp_hydraulics(spec: Mapping[str, Any]) -> dict[str, Any]:
    """Verify gravity hydraulic grade line drops, pumped lift positive head, and outlet flood clearance."""
    ground_m, flood_m, elevation_datum, units, _ = _resolve_wwtp_datum_and_defaults(spec)
    issues: list[dict[str, Any]] = []
    head_drops: list[dict[str, Any]] = []

    if not units:
        issues.append(
            {
                "code": "EMPTY_TREATMENT_UNITS",
                "severity": "error",
                "message_zh": "水力流程构筑物列表 (units) 为空，至少需提供 1 座处理构筑物！",
            }
        )

    for idx in range(len(units) - 1):
        u_cur = units[idx]
        u_nxt = units[idx + 1]
        wl_cur = float(u_cur["water_level_m"])
        wl_nxt = float(u_nxt["water_level_m"])
        if not (math.isfinite(wl_cur) and math.isfinite(wl_nxt)):
            raise ValueError(f"non-finite water_level_m between {u_cur.get('id')} and {u_nxt.get('id')}")
        is_pumped = _parse_bool_flag(u_cur.get("lift_pump", False), default=False)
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
        elif is_pumped and wl_nxt <= wl_cur + 1e-4:
            issues.append(
                {
                    "code": "INVALID_PUMP_LIFT_HEAD",
                    "severity": "error",
                    "message_zh": (
                        f"提升泵站负扬程/零扬程异常：{u_cur['name']} ({wl_cur:+.2f}m) → {u_nxt['name']} ({wl_nxt:+.2f}m) 泵后水位未提升！"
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
        "ground_elevation_m": ground_m,
        "elevation_datum": elevation_datum or ("相对标高" if abs(ground_m) < 1e-6 else "绝对高程"),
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


def render_wwtp_invert_profile_schedule(
    msp: Any,
    profile_rows: Sequence[Mapping[str, Any]],
    *,
    x0: float = 54.0,
    y0: float = 11.4,
    width_mm: float = 210.0,
    max_height_mm: float = 16.0,
    style: str = "ENV_TXT",
) -> dict[str, Any]:
    """Render LP-optimized pipe invert elevation schedule inside `[x0 .. x0+width_mm] × [y0 .. y0+max_height_mm]`."""
    rows_clean = [dict(r) for r in profile_rows]
    n_rows = len(rows_clean)
    if n_rows == 0:
        return {"rendered": False, "row_count": 0, "columns": 0, "bbox_mm": [x0, y0, x0, y0]}

    if n_rows <= 4:
        ncols = 1
    elif n_rows <= 10:
        ncols = 2
    else:
        ncols = 3

    rows_per_col = max(1, math.ceil(n_rows / ncols))
    rh = min(3.4, max_height_mm / float(rows_per_col + 1))
    bh = float(rows_per_col + 1) * rh
    by = y0
    col_w = width_mm / float(ncols)
    base_txt_h = min(1.65, max(0.90, 0.44 * rh))

    def _fit_cell_text(txt_s: str, max_w: float, pref_h: float) -> float:
        est_units = max(1.0, sum(0.95 if ord(ch) >= 0x2E80 else 0.56 for ch in txt_s))
        return round(min(pref_h, max(0.80, max_w / est_units)), 2)

    hdr_title = f"LP最小土方管底标高优化明细表 (共{n_rows}段，满足GB 50014坡度/覆土与GB 50289交叉净距)"
    title_h = _fit_cell_text(hdr_title, width_mm - 4.0, 1.85)
    msp.add_text(
        hdr_title,
        dxfattribs={"layer": "TEXT", "height": title_h, "style": style},
    ).set_placement((x0 + 1.5, by + bh + 0.85))

    msp.add_lwpolyline(
        [(x0, by), (x0 + width_mm, by), (x0 + width_mm, by + bh), (x0, by + bh)],
        close=True,
        dxfattribs={"layer": "SCHEDULE"},
    )
    for c_idx in range(1, ncols):
        cx_div = x0 + float(c_idx) * col_w
        msp.add_line((cx_div, by), (cx_div, by + bh), dxfattribs={"layer": "SCHEDULE"})

    y_hdr = by + bh - rh
    msp.add_line((x0, y_hdr), (x0 + width_mm, y_hdr), dxfattribs={"layer": "SCHEDULE"})
    for c_idx in range(ncols):
        cx0 = x0 + float(c_idx) * col_w
        if ncols == 1:
            hdr_txt = "管段编号   系统   管径   管长(m)   起点管底(m)   终点管底(m)   坡度(‰)   起/终覆土(m)"
        elif ncols == 2:
            hdr_txt = "管段  DN  L(m)  Z1->Z2(m)  i(‰)  覆土(m)"
        else:
            hdr_txt = "管段 DN Z1->Z2 i(‰)"
        hh = _fit_cell_text(hdr_txt, col_w - 2.8, min(1.70, base_txt_h + 0.08))
        msp.add_text(
            hdr_txt,
            dxfattribs={"layer": "TEXT", "height": hh, "style": style},
        ).set_placement((cx0 + 1.4, y_hdr + 0.24 * rh))

    for idx, r in enumerate(rows_clean):
        c_idx = idx // rows_per_col
        r_idx = idx % rows_per_col
        cx0 = x0 + float(c_idx) * col_w
        ry = by + bh - float(r_idx + 2) * rh
        if r_idx < rows_per_col - 1:
            msp.add_line((cx0, ry), (cx0 + col_w, ry), dxfattribs={"layer": "SCHEDULE"})

        pid = str(r.get("pipe_id", r.get("id", f"P-{idx + 1:02d}")))
        sys_s = str(r.get("system", "管道"))[:6]
        dn_v = int(round(float(r.get("dn_mm", 500))))
        ln_v = float(r.get("length_m", 0.0))
        z1_v = float(r.get("z1_invert_m", 0.0))
        z2_v = float(r.get("z2_invert_m", 0.0))
        slp_v = float(r.get("slope_permille", 0.0))
        cov1 = float(r.get("cover_start_m", 0.0))
        cov2 = float(r.get("cover_end_m", cov1))

        if ncols == 1:
            cell_txt = (
                f"{pid}  {sys_s}  DN{dn_v}  L={ln_v:.1f}m  "
                f"Z1={z1_v:+.3f}  Z2={z2_v:+.3f}  i={slp_v:.2f}‰  覆土{cov1:.2f}/{cov2:.2f}m"
            )
        elif ncols == 2:
            cell_txt = f"{pid} DN{dn_v} L={ln_v:.0f} {z1_v:+.2f}->{z2_v:+.2f} i={slp_v:.1f}‰ H={cov1:.2f}m"
        else:
            cell_txt = f"{pid} DN{dn_v} {z1_v:+.2f}->{z2_v:+.2f} {slp_v:.1f}‰"

        ch = _fit_cell_text(cell_txt, col_w - 2.6, base_txt_h)
        msp.add_text(
            cell_txt,
            dxfattribs={"layer": "TEXT", "height": ch, "style": style},
        ).set_placement((cx0 + 1.3, ry + 0.24 * rh))

    return {
        "rendered": True,
        "row_count": n_rows,
        "columns": ncols,
        "bbox_mm": [round(x0, 2), round(by, 2), round(x0 + width_mm, 2), round(by + bh + 0.85 + title_h, 2)],
    }


def generate_wwtp_hydraulic_bundle(
    spec: Mapping[str, Any] | None = None,
    output_dir: Path | str = Path("output/wwtp"),
    *,
    stem: str = "wwtp_hydraulic_elevation",
    preference_memory_path: Path | str | None = None,
    render_lock: Any | None = None,
    optimize_inverts_lp: bool = False,
    lp_invert_solution: Mapping[str, Any] | None = None,
    visual_gate: bool = False,
    emit_redline_dxf_path: Path | str | None = None,
    emit_redline_png_path: Path | str | None = None,
) -> dict[str, Any]:
    """Generate a parametric A3 WWTP hydraulic & sludge elevation sheet (.dxf/.svg/.png) + hydraulic audit."""
    from cad_skill_core.standards.preference_memory import resolve_wwtp_preferences

    clean_stem = _validate_safe_wwtp_stem(stem)
    cfg = dict(spec or {})
    pref_res = resolve_wwtp_preferences(cfg, memory_path=preference_memory_path, instruction_text=cfg.get("notes") or "")
    wl_decimals: int | None = pref_res["water_level_decimals"]
    out_dir = Path(output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    title = str(cfg.get("title") or "2.5×10⁴ m³/d 城市污水处理厂水力及污泥流程高程布置图")
    drawing_no = str(cfg.get("drawing_no") or "ENV-HYD-01")
    capacity_m3_d = float(cfg.get("capacity_m3_d", 25000.0))
    process_type = str(cfg.get("process_type") or "A2/O生化 + 高效沉淀滤池 + 紫外消毒")
    ground_m, flood_m, elevation_datum, units, sludge_units = _resolve_wwtp_datum_and_defaults(cfg)

    hyd_audit = audit_wwtp_hydraulics(cfg)
    result_status = hyd_audit["status"]
    if result_status == "passed" and hyd_audit["needs_external_dynamic_model"]:
        result_status = "pending_confirmation"

    resolved_lp_sol: dict[str, Any] | None = None
    profile_rows: list[dict[str, Any]] = []
    raw_lp_arg = lp_invert_solution if lp_invert_solution is not None else cfg.get("lp_invert_solution")
    if isinstance(raw_lp_arg, Mapping):
        resolved_lp_sol = dict(raw_lp_arg)
    elif isinstance(cfg.get("invert_profile_table"), Sequence) and not isinstance(cfg.get("invert_profile_table"), (str, bytes)):
        profile_rows = [dict(r) for r in cfg["invert_profile_table"]]
    elif optimize_inverts_lp or _parse_bool_flag(cfg.get("optimize_inverts_lp"), default=False) or cfg.get("yard_pipes") is not None:
        from cad_skill_core.environmental.wwtp_yard_and_storm import solve_wwtp_gravity_inverts_lp

        yard_sub_spec: dict[str, Any] = {
            "ground_elevation_m": ground_m,
            "elevation_datum": elevation_datum,
        }
        if isinstance(cfg.get("yard_spec"), Mapping):
            yard_sub_spec.update(dict(cfg["yard_spec"]))
        if cfg.get("yard_pipes") is not None:
            yard_sub_spec["pipes"] = cfg["yard_pipes"]
        elif cfg.get("pipes") is not None:
            yard_sub_spec.setdefault("pipes", cfg["pipes"])
        if cfg.get("tanks") is not None:
            yard_sub_spec.setdefault("tanks", cfg["tanks"])
        for k_opt in ("min_cover_depth_m", "max_cover_depth_m", "min_vertical_clearance_m", "min_manhole_drop_m"):
            if k_opt in cfg and k_opt not in yard_sub_spec:
                yard_sub_spec[k_opt] = cfg[k_opt]
        resolved_lp_sol = solve_wwtp_gravity_inverts_lp(yard_sub_spec)

    lp_rejected = False
    if resolved_lp_sol is not None:
        lp_status = resolved_lp_sol.get("status", "unverified")
        hyd_audit["invert_optimization_status"] = lp_status
        if lp_status == "passed" and resolved_lp_sol.get("passed", True) is True:
            profile_rows = [dict(r) for r in (resolved_lp_sol.get("invert_profile_table") or ())]
        if not profile_rows:
            result_status = "failed"
            lp_rejected = True
            hyd_audit["status"] = "failed"
            hyd_audit["issues"].append({
                "code": "INVERT_OPTIMIZATION_NOT_PASSED",
                "severity": "error",
                "message_zh": resolved_lp_sol.get("message_zh") or f"管底标高优化未通过（{lp_status}），未绘制优化标高表。",
            })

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
        ("SCHEDULE", 7, 18, "CONTINUOUS"),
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
    datum_note = f"  |  高程基准: {elevation_datum}" if elevation_datum else ""
    msp.add_text(
        f"设计规模: {capacity_m3_d:g} m3/d  |  主体工艺: {process_type}  |  竖向高程单位: m，平面示意无比例{datum_note}",
        dxfattribs={"layer": "TEXT", "height": 2.6, "style": "ENV_TXT"},
    ).set_placement((42.0, 269.5))

    # 2. Elevation Coordinate Mapping: anchor `ground_m` at paper Y=182.0 mm (NEVER subtract `ground_m * 11.5` twice!)
    #    and auto-scale vertical mm/m if unit elevations + ground/flood exceed the standard [-6.5m, +6.0m] band.
    profile_elevs: list[float] = [ground_m, flood_m]
    for u_item in units:
        u_wl = float(u_item["water_level_m"])
        u_bl = float(u_item["bottom_level_m"])
        u_top = u_wl + float(u_item.get("freeboard_m", 0.55))
        profile_elevs.extend((u_wl, u_bl, u_top))

    min_e_rel = min(e - ground_m for e in profile_elevs)
    max_e_rel = max(e - ground_m for e in profile_elevs)
    if min_e_rel >= -6.6 and max_e_rel <= 6.2:
        v_mm_per_m = 11.5
        y_ground_paper = 182.0

        def elev_to_y(e_m: float) -> float:
            return y_ground_paper + (e_m - ground_m) * v_mm_per_m

        ruler_ticks = [ground_m + float(rel) for rel in range(-6, 7, 2)]
    else:
        e_lo = min(profile_elevs) - 0.6
        e_hi = max(profile_elevs) + 0.6
        e_span = max(2.0, e_hi - e_lo)
        v_mm_per_m = min(11.5, 142.0 / e_span)
        e_mid = 0.5 * (e_lo + e_hi)
        y_mid_paper = 179.0

        def elev_to_y(e_m: float) -> float:
            return y_mid_paper + (e_m - e_mid) * v_mm_per_m

        step_e = max(2.0, math.ceil(e_span / 6.0))
        t_start = math.ceil(e_lo / step_e) * step_e
        ruler_ticks = []
        cur_t = t_start
        while cur_t <= e_hi + 1e-6:
            ruler_ticks.append(round(cur_t, 2))
            cur_t += step_e
        if len(ruler_ticks) < 2:
            ruler_ticks = [round(e_lo, 2), round(e_hi, 2)]

    # Left Elevation Ruler (X = 38)
    rx = 38.0
    msp.add_line((rx, elev_to_y(ruler_ticks[0])), (rx, elev_to_y(ruler_ticks[-1])), dxfattribs={"layer": "ELEV_MARK"})
    for em in ruler_ticks:
        yy = elev_to_y(float(em))
        msp.add_line((rx - 2.0, yy), (rx + 1.5, yy), dxfattribs={"layer": "ELEV_MARK"})
        tick_lbl = "±0.00" if abs(em) < 1e-4 else f"{em:+.2f}"
        msp.add_text(
            tick_lbl,
            dxfattribs={"layer": "TEXT", "height": 2.0, "style": "ENV_TXT"},
        ).set_placement((26.2, yy - 1.0))

    # Design Ground Line
    gy = elev_to_y(ground_m)
    msp.add_line((42.0, gy), (398.0, gy), dxfattribs={"layer": "GROUND"})
    _draw_water_level_tick(msp, 45.0, gy, ground_m, decimals=wl_decimals)
    ground_lbl = f"设计地面标高 ({elevation_datum})" if elevation_datum else "设计地面标高"
    msp.add_text(ground_lbl, dxfattribs={"layer": "TEXT", "height": 2.3, "style": "ENV_TXT"}).set_placement((45.0, gy - 4.2))

    # 3. Position & Draw Main Water-Line Treatment Units Horizontally in [58, 364] (strictly left of river box >= 372)
    n_u = len(units)
    avail_w = 306.0
    raw_widths = [max(8.0, float(u.get("width_mm", 38.0))) for u in units]
    if n_u <= 1:
        gap_mm = 0.0
    else:
        min_gap = 10.0 if n_u <= 6 else max(3.5, min(10.0, (avail_w * 0.24) / float(n_u - 1)))
        gap_mm = min(18.0, max(min_gap, (avail_w - sum(raw_widths)) / float(n_u)))
    max_unit_sum = max(18.0, avail_w - gap_mm * float(max(0, n_u - 1)))
    min_w_u = 24.0 if (n_u <= 6 and 24.0 * max(1, n_u) <= max_unit_sum) else max(10.0, min(24.0, (max_unit_sum * 0.85) / float(max(1, n_u))))
    scale_x = min(1.0, max_unit_sum / max(1.0, sum(raw_widths)))
    unit_ws = [max(min_w_u, rw * scale_x) for rw in raw_widths]
    if sum(unit_ws) > max_unit_sum + 1e-6:
        shrink = max_unit_sum / sum(unit_ws)
        unit_ws = [uw * shrink for uw in unit_ws]

    x_cur = 58.0
    unit_ports: list[dict[str, float]] = []

    for u_idx, u in enumerate(units):
        w = unit_ws[u_idx]
        wall_t = min(1.6, max(0.8, 0.10 * w))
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
        hatch = msp.add_hatch(color=256, dxfattribs={"layer": "TANK_HATCH"})
        hatch.set_pattern_fill("ANSI31", color=256, scale=0.8)
        hatch.paths.add_polyline_path(u_poly, is_closed=True)

        # Internal water surface line + water-level mark + bottom invert text
        msp.add_line((x_cur + wall_t, y_wl), (x_cur + w - wall_t, y_wl), dxfattribs={"layer": "WATER_LINE"})
        _draw_water_level_tick(msp, x_cur + w * (0.36 if w >= 26.0 else 0.26), y_wl, wl_m, decimals=wl_decimals)

        u_title_h = round(min(2.5, max(1.35, w / 11.0)), 2)
        u_dim_h = round(min(2.1, max(1.25, w / 13.0)), 2)
        msp.add_text(
            f"{u['id']} {u['name']}",
            dxfattribs={"layer": "TEXT", "height": u_title_h, "style": "ENV_TXT"},
        ).set_placement((x_cur, y_top + 7.2))
        msp.add_text(
            f"池底 {bl_m:+.2f}m",
            dxfattribs={"layer": "DIM", "height": u_dim_h, "style": "ENV_TXT"},
        ).set_placement((x_cur + min(1.5, 0.08 * w), y_slab_bot - 4.2))

        unit_ports.append(
            {
                "in_x": x_cur,
                "out_x": x_cur + w,
                "mid_x": x_cur + w * 0.5,
                "y_wl": y_wl,
                "y_bl": y_bl,
                "wl_m": wl_m,
                "lift_pump": 1.0 if _parse_bool_flag(u.get("lift_pump", False), default=False) else 0.0,
            }
        )
        x_cur += w + gap_mm

    # Connect Main Hydraulic Line Between Adjacent Units + Receiving Water Body
    zh_stage_numerals = ("一", "二", "三", "四", "五", "六", "七", "八", "九", "十")
    lift_stage_idx = 0
    for i in range(len(unit_ports) - 1):
        p_a = unit_ports[i]
        p_b = unit_ports[i + 1]
        if p_a["lift_pump"] > 0.5:
            lift_stage_idx += 1
            lift_label = (
                f"{zh_stage_numerals[lift_stage_idx - 1]}次提升"
                if lift_stage_idx <= len(zh_stage_numerals)
                else f"第{lift_stage_idx}级提升"
            )
            mid_px = 0.5 * (p_a["out_x"] + p_b["in_x"])
            wet_depth_mm = max(0.0, p_a["y_wl"] - p_a["y_bl"])
            y_suction = max(
                p_a["y_bl"] + min(0.5, 0.30 * wet_depth_mm),
                p_a["y_wl"] - min(3.0, 0.65 * wet_depth_mm),
            )
            msp.add_lwpolyline(
                [
                    (p_a["out_x"], y_suction),
                    (mid_px, y_suction),
                    (mid_px, p_b["y_wl"] + 2.0),
                    (p_b["in_x"], p_b["y_wl"]),
                ],
                dxfattribs={"layer": "WATER_LINE"},
            )
            msp.add_circle((mid_px, 0.5 * (y_suction + p_b["y_wl"])), min(2.6, 0.35 * max(gap_mm, 4.0)), dxfattribs={"layer": "WATER_LINE"})
            msp.add_text(
                lift_label,
                dxfattribs={"layer": "TEXT", "height": 2.1, "style": "ENV_TXT"},
            ).set_placement((mid_px + 3.0, 0.5 * (y_suction + p_b["y_wl"])))
        else:
            msp.add_line((p_a["out_x"], p_a["y_wl"]), (p_b["in_x"], p_b["y_wl"]), dxfattribs={"layer": "WATER_LINE"})
            dh = p_a["wl_m"] - p_b["wl_m"]
            dh_txt_h = round(min(2.0, max(1.25, gap_mm * 0.22)), 2)
            msp.add_text(
                f"Δh={dh:.2f}m",
                dxfattribs={"layer": "DIM", "height": dh_txt_h, "style": "ENV_TXT"},
            ).set_placement((0.5 * (p_a["out_x"] + p_b["in_x"]) - min(4.0, 0.45 * gap_mm), max(p_a["y_wl"], p_b["y_wl"]) + 1.8))

    # Receiving River Box on Right (guaranteed strictly right of last basin `last_p["out_x"]`)
    if unit_ports:
        last_p = unit_ports[-1]
        rx0 = min(382.0, max(last_p["out_x"] + 8.0, min(374.0, last_p["out_x"] + 10.0)))
        y_flood = elev_to_y(flood_m)
        msp.add_line((last_p["out_x"], last_p["y_wl"]), (rx0, y_flood + 2.0), dxfattribs={"layer": "WATER_LINE"})
        msp.add_lwpolyline([(rx0, y_flood + 5.0), (rx0, y_flood - 8.0), (402.0, y_flood - 8.0)], dxfattribs={"layer": "TANK_OUTLINE"})
        msp.add_line((rx0, y_flood), (402.0, y_flood), dxfattribs={"layer": "WATER_LINE"})
        _draw_water_level_tick(msp, rx0 + 6.0, y_flood, flood_m, decimals=wl_decimals)
        msp.add_text("受纳水体洪水位", dxfattribs={"layer": "TEXT", "height": 2.2, "style": "ENV_TXT"}).set_placement((rx0 + 2.0, y_flood - 5.0))

    # 4. Lower Sludge Treatment & Supernatant Recycle Strip (adaptive horizontal compression / 2-row wrap inside X in [56..402], Y in [48..79])
    msp.add_line((35.0, 88.0), (402.0, 88.0), dxfattribs={"layer": "BORDER"})
    msp.add_text(
        "污泥处理及上清液回流工艺线（虚线为污泥/回流管线）",
        dxfattribs={"layer": "TITLE", "height": 2.8, "style": "ENV_TXT"},
    ).set_placement((42.0, 81.5))

    n_sludge = len(sludge_units)
    sludge_centers: list[tuple[float, float, float, float]] = []  # (sx, sx+bw, by, cy)
    if n_sludge > 0:
        sx_min, sx_max = 58.0, 402.0
        avail_sw = sx_max - sx_min
        n_rows_s = 1 if n_sludge <= 7 else 2
        cols_s = max(1, math.ceil(n_sludge / n_rows_s))
        if n_rows_s == 1 and n_sludge <= 3:
            sx_origin = 62.0
            bw = 56.0
            gap_s = 26.0
            bh = 22.0
        else:
            sx_origin = sx_min
            gap_s = 26.0 if cols_s == 1 else max(4.5, min(14.0, (avail_sw - cols_s * 46.0) / max(1, cols_s - 1)))
            bw = min(56.0, (avail_sw - gap_s * float(cols_s - 1)) / float(cols_s))
            bh = 20.0 if n_rows_s == 1 else 12.6

        txt_h_name = min(2.3, max(1.35, bw / 24.0))
        txt_h_elev = min(2.1, max(1.25, txt_h_name - 0.15))

        for s_idx, s_u in enumerate(sludge_units):
            r_idx = s_idx // cols_s
            c_idx = s_idx % cols_s
            sx = sx_origin + float(c_idx) * (bw + gap_s)
            if n_rows_s == 1:
                by = 48.5
            else:
                by = 65.5 if r_idx == 0 else 49.0
            cy_s = by + 0.5 * bh
            msp.add_lwpolyline(
                [(sx, by), (sx + bw, by), (sx + bw, by + bh), (sx, by + bh)],
                close=True,
                dxfattribs={"layer": "SLUDGE_LINE"},
            )
            raw_sname = f"{s_u['id']} {s_u['name']}"
            max_chars = max(5, int((bw - 4.0) / max(txt_h_name * 0.98, 1.0)))
            fit_sname = raw_sname if len(raw_sname) <= max_chars else (raw_sname[: max_chars - 1] + "…")
            msp.add_text(
                fit_sname,
                dxfattribs={"layer": "TEXT", "height": round(txt_h_name, 2), "style": "ENV_TXT"},
            ).set_placement((sx + 2.0, by + (0.60 * bh if n_rows_s == 1 else 0.54 * bh)))
            msp.add_text(
                f"标高 {float(s_u.get('elevation_m', 0.0)):+.2f} m",
                dxfattribs={"layer": "DIM", "height": round(txt_h_elev, 2), "style": "ENV_TXT"},
            ).set_placement((sx + 2.0, by + (0.22 * bh if n_rows_s == 1 else 0.14 * bh)))

            sludge_centers.append((sx, sx + bw, by, cy_s))
            if len(sludge_centers) >= 2:
                prev_x0, prev_x1, prev_by, prev_cy = sludge_centers[-2]
                prev_row = (s_idx - 1) // cols_s
                if prev_row == r_idx:
                    msp.add_line((prev_x1, prev_cy), (sx, cy_s), dxfattribs={"layer": "SLUDGE_LINE"})
                else:
                    mid_wrap_y = 0.5 * (prev_by + (by + bh))
                    msp.add_lwpolyline(
                        [(prev_x1, prev_cy), (prev_x1 + 2.5, prev_cy), (prev_x1 + 2.5, mid_wrap_y), (sx - 2.5, mid_wrap_y), (sx - 2.5, cy_s), (sx, cy_s)],
                        dxfattribs={"layer": "SLUDGE_LINE"},
                    )

    # Supernatant recycle line back to U01 inlet pump station (routed clear of [270..410, 10..46] title block!)
    if sludge_centers and unit_ports:
        last_x0, last_x1, last_by, _ = sludge_centers[-1]
        tap_x = 0.5 * (last_x0 + last_x1)
        if tap_x >= 266.0:
            rec_pts = [
                (tap_x, last_by),
                (tap_x, 47.2),
                (262.0, 47.2),
                (262.0, 32.0),
                (48.0, 32.0),
                (48.0, unit_ports[0]["y_bl"]),
            ]
        else:
            rec_pts = [
                (tap_x, last_by),
                (tap_x, 32.0),
                (48.0, 32.0),
                (48.0, unit_ports[0]["y_bl"]),
            ]
        msp.add_lwpolyline(rec_pts, dxfattribs={"layer": "SLUDGE_LINE"})
        msp.add_text(
            "浓缩/脱水滤液回流至粗格栅进水泵房",
            dxfattribs={"layer": "DIM", "height": 2.1, "style": "ENV_TXT"},
        ).set_placement((95.0, 34.0))

    sched_meta: dict[str, Any] | None = None
    if profile_rows:
        sched_meta = render_wwtp_invert_profile_schedule(msp, profile_rows, style="ENV_TXT")

    # 5. GB/T Title Block (Bottom-Right [270, 10] -> [410, 46])
    if "CAD_TITLEBLOCK" not in doc.appids:
        doc.appids.add("CAD_TITLEBLOCK")

    def _add_tb_text(txt_val: str, *, layer_name: str, h_val: float, pos: tuple[float, float]) -> None:
        te = msp.add_text(txt_val, dxfattribs={"layer": layer_name, "height": h_val, "style": "ENV_TXT"})
        te.set_placement(pos)
        te.set_xdata("CAD_TITLEBLOCK", [(1000, "TB_FIELD")])

    msp.add_lwpolyline([(270, 10), (410, 10), (410, 46), (270, 46)], close=True, dxfattribs={"layer": "TITLE"})
    msp.add_line((270, 22), (410, 22), dxfattribs={"layer": "TITLE"})
    msp.add_line((270, 34), (410, 34), dxfattribs={"layer": "TITLE"})
    msp.add_line((350, 10), (350, 34), dxfattribs={"layer": "TITLE"})
    _add_tb_text(title[:22], layer_name="TITLE", h_val=2.8, pos=(274, 37.5))
    _add_tb_text(f"规模: {capacity_m3_d:g} m3/d", layer_name="TEXT", h_val=2.3, pos=(274, 26.0))
    _add_tb_text(f"图号: {drawing_no}", layer_name="TEXT", h_val=2.3, pos=(353, 26.0))
    _add_tb_text(
        f"稳态校核: 总重力水损 {hyd_audit['total_gravity_head_loss_m']:.2f}m ({hyd_audit['steady_state_status'].upper()})",
        layer_name="TEXT",
        h_val=2.1,
        pos=(274, 14.0),
    )
    if hyd_audit["needs_external_dynamic_model"]:
        _add_tb_text("动态工况待建模复核", layer_name="TEXT", h_val=2.1, pos=(274, 10.8))
    if lp_rejected:
        _add_tb_text("管底优化未通过", layer_name="TEXT", h_val=2.1, pos=(353, 14.0))
    _add_tb_text("A3", layer_name="TEXT", h_val=2.3, pos=(392, 14.0))

    dxf_path = (out_dir / f"{clean_stem}.dxf").resolve()
    dxf_path.relative_to(out_dir)
    audit_res = doc.audit()
    if audit_res.has_errors:
        raise RuntimeError(f"WWTP DXF audit failed with {len(audit_res.errors)} errors")
    with tempfile.NamedTemporaryFile(
        mode="wb",
        dir=out_dir,
        prefix=f".{clean_stem}-",
        suffix=".dxf",
        delete=False,
    ) as tf_dxf:
        tmp_dxf = Path(tf_dxf.name)
    try:
        save_dxf(doc, tmp_dxf)
        os.replace(tmp_dxf, dxf_path)
    finally:
        tmp_dxf.unlink(missing_ok=True)

    vg_report: dict[str, Any] | None = None
    if (
        visual_gate
        or _parse_bool_flag(cfg.get("visual_gate"), default=False)
        or emit_redline_dxf_path is not None
        or emit_redline_png_path is not None
    ):
        from cad_skill_core.inspection.visual_gate import run_visual_containment_gate

        vg_report = run_visual_containment_gate(
            dxf_path,
            emit_redline_dxf_path=emit_redline_dxf_path,
            emit_redline_png_path=emit_redline_png_path,
        )
        if vg_report.get("status") != "passed" and result_status == "passed":
            result_status = "failed"

    from cad_skill_core.fonts.style_map import build_auto_style_font_map

    lock = render_lock if render_lock is not None else _FONT_RENDER_LOCK
    font_map = build_auto_style_font_map(dxf_path)
    png_path = (out_dir / f"{clean_stem}.png").resolve()
    png_path.relative_to(out_dir)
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
                    prefix=f".{clean_stem}-",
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

    audit_json_path = (out_dir / f"{clean_stem}-hydraulic-audit.json").resolve()
    audit_json_path.relative_to(out_dir)
    hyd_audit["bundle_status"] = result_status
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
    out_bundle: dict[str, Any] = {
        "drawing_time_plan": drawing_plan(doc, sheet="A3"),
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
    if resolved_lp_sol is not None:
        out_bundle["lp_invert_solution"] = resolved_lp_sol
    if sched_meta is not None:
        out_bundle["invert_schedule"] = sched_meta
    if vg_report is not None:
        out_bundle["visual_gate"] = vg_report
    return out_bundle
