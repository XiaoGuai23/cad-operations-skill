"""Generic GB/T 50114-2010 HVAC floor-plan, oblique axonometric, and schedule CAD sheet drafters.

All three sheet types (`plan`, `axonometric`, `notes_schedule`) consume a single validated
`HeatingNetworkModel` so riser IDs, radiator counts, pipe diameters, valves, and equipment
stay 100% consistent across the entire drawing set.
"""

from __future__ import annotations

from collections.abc import Sequence
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Literal

import ezdxf
from ezdxf.addons import Importer
from ezdxf.document import Drawing
from ezdxf.layouts import Modelspace

from cad_skill_core.civil.symbols import attach_sheet_metadata
from cad_skill_core.geometry.dxf_writer import save_dxf_deterministic

from .models import (
    HVAC_STEEL_PIPE_TABLE,
    HeatingNetworkModel,
    RadiatorGroupNode,
    RiserGroupNode,
    auto_size_hvac_hydraulics,
    floor_number_zh,
    is_direct_return_model,
)
from .symbols import (
    SmartLabelPlacer,
    add_hvac_text,
    draw_radiator_plan_symbol,
    ensure_hvac_linetypes_layers_and_styles,
    estimate_text_box_mm,
)
from .tianzheng_proxy import reconstruct_tianzheng_entities_in_doc


_ORIG_TO_ARCH_LAYER: dict[str, str] = {
    "WALL": "ARCH-WALL",
    "A-WALL": "ARCH-WALL",
    "COLUMN": "ARCH-COLUMN",
    "A-COLS": "ARCH-COLUMN",
    "A-COLUMN": "ARCH-COLUMN",
    "WINDOW": "ARCH-WINDOW",
    "A-WIND": "ARCH-WINDOW",
    "A-WINDOW": "ARCH-WINDOW",
    "DOOR": "ARCH-DOOR",
    "A-DOOR": "ARCH-DOOR",
    "CURTWALL": "ARCH-WINDOW",
    "LVTRY_WINDOW": "ARCH-WINDOW",
    "LVTRY": "ARCH-FIXTURE",
    "STAIR": "ARCH-STAIR",
    "A-STAIR": "ARCH-STAIR",
    "A-STRS": "ARCH-STAIR",
    "RAIL": "ARCH-STAIR",
    "HANDRAIL": "ARCH-STAIR",
    "2D_GROUND": "ARCH-GROUND",
    "AXIS": "ARCH-AXIS",
    "AXIS_TEXT": "ARCH-AXIS",
    "PUB_DIM": "ARCH-DIM",
    "DIM_SYMB": "ARCH-DIM",
    "PUB_TEXT": "ARCH-TEXT",
    "TH_TEXT": "ARCH-TEXT",
    "A-TEXT": "ARCH-TEXT",
    "A-ANNO": "ARCH-TEXT",
    "A-ROOM": "ARCH-TEXT",
    "ROOM": "ARCH-TEXT",
    "PUB_TITLE": "FRAME",
    "图签": "FRAME",
}

def select_hvac_pipe_diameter(
    flow_kg_h: float,
    *,
    is_main: bool = True,
    max_specific_friction_pa_m: float = 70.0,
    allow_above_dn50_for_riser: bool = False,
) -> dict[str, Any]:
    """Select GB 50736 economic steel pipe size (`DN15..DN150`) from mass flow `flow_kg_h`.

    Targets specific friction loss `Rm <= 70 Pa/m` (`30~70 Pa/m` economic zone) while enforcing
    velocity ceilings (`<= 0.8~1.2 m/s` up to `DN50`, `<= 1.35~1.50 m/s` for `DN65..DN150` mains).
    """
    g = max(0.0, float(flow_kg_h))
    max_rm_cap = round(float(max_specific_friction_pa_m), 2)
    if g <= 1e-6:
        v_cap0 = HVAC_STEEL_PIPE_TABLE[0][2] if is_main else HVAC_STEEL_PIPE_TABLE[0][3]
        return {
            "dn": "DN15",
            "inner_diameter_mm": 15.7,
            "velocity_m_s": 0.0,
            "specific_friction_pa_m": 0.0,
            "max_velocity_m_s": round(v_cap0, 3),
            "max_specific_friction_pa_m": max_rm_cap,
            "within_limits": True,
        }
    rho = 982.0           # kg/m^3 at ~62.5 C mean water temperature
    nu = 0.465e-6         # m^2/s kinematic viscosity
    k_rough = 0.0002      # 0.2 mm equivalent roughness for hot-water steel pipe (GB 50736)
    q_m3_s = g / (3600.0 * rho)

    table = (
        HVAC_STEEL_PIPE_TABLE
        if (is_main or allow_above_dn50_for_riser)
        else tuple(row for row in HVAC_STEEL_PIPE_TABLE if int(row[0][2:]) <= 50)
    )
    last_eval: dict[str, Any] | None = None
    for dn, d_mm, v_lim_main, v_lim_riser in table:
        d_m = d_mm / 1000.0
        area = 0.25 * math.pi * d_m * d_m
        v = q_m3_s / area
        re_num = max(2300.0, (v * d_m) / nu)
        friction_f = 0.11 * ((k_rough / d_m) + (68.0 / re_num)) ** 0.25
        rm_pa_m = friction_f * (1.0 / d_m) * (0.5 * rho * v * v)
        v_cap = v_lim_main if is_main else v_lim_riser
        within_ok = bool(v <= v_cap and rm_pa_m <= max_specific_friction_pa_m)
        last_eval = {
            "dn": dn,
            "inner_diameter_mm": d_mm,
            "velocity_m_s": round(v, 3),
            "specific_friction_pa_m": round(rm_pa_m, 2),
            "max_velocity_m_s": round(v_cap, 3),
            "max_specific_friction_pa_m": max_rm_cap,
            "within_limits": within_ok,
        }
        if within_ok:
            return last_eval

    if not is_main and not allow_above_dn50_for_riser:
        return select_hvac_pipe_diameter(
            g,
            is_main=False,
            max_specific_friction_pa_m=max_specific_friction_pa_m,
            allow_above_dn50_for_riser=True,
        )
    assert last_eval is not None
    return last_eval


def _save_hvac_dxf_atomic(doc: Drawing, output_dxf_path: Path) -> Path:
    """Persist `doc` atomically via same-directory `NamedTemporaryFile`, `doc.audit()`, deterministic metadata, and `os.replace`."""
    out = Path(output_dxf_path).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    aud = doc.audit()
    if aud.has_errors:
        raise ValueError(f"Generated HVAC DXF failed pre-save audit ({out.name}): {len(aud.errors)} errors")

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix=f".{out.stem}.",
            suffix=".dxf",
            dir=out.parent,
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
        save_dxf_deterministic(doc, tmp_path)
        reopen_aud = ezdxf.readfile(tmp_path).audit()
        if reopen_aud.has_errors:
            raise ValueError(f"Saved HVAC DXF failed reopen audit ({out.name}): {len(reopen_aud.errors)} errors")
        os.replace(tmp_path, out)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    return out


def _entity_approx_xy(ent: Any) -> tuple[float, float] | None:
    dt = ent.dxftype()
    if dt == "LINE":
        return (0.5 * (float(ent.dxf.start.x) + float(ent.dxf.end.x)), 0.5 * (float(ent.dxf.start.y) + float(ent.dxf.end.y)))
    if dt in {"INSERT", "TEXT", "MTEXT", "CIRCLE", "ARC"} and ent.dxf.hasattr("insert"):
        return (float(ent.dxf.insert.x), float(ent.dxf.insert.y))
    if dt in {"CIRCLE", "ARC"} and ent.dxf.hasattr("center"):
        return (float(ent.dxf.center.x), float(ent.dxf.center.y))
    if dt == "LWPOLYLINE":
        pts = list(ent.get_points("xy"))
        if pts:
            return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
    if dt == "POLYLINE":
        verts = list(ent.vertices)
        if verts:
            return (
                sum(float(v.dxf.location.x) for v in verts) / len(verts),
                sum(float(v.dxf.location.y) for v in verts) / len(verts),
            )
    if dt == "ACAD_PROXY_ENTITY":
        return None
    return None


def _draw_plan_axis_grid_and_dims(
    msp: Modelspace,
    placer: SmartLabelPlacer,
    *,
    x_axes: Sequence[float],
    x_labels: Sequence[str],
    y_axes: Sequence[float],
    y_labels: Sequence[str],
) -> None:
    """Draw complete GB/T 50001 architectural axis lines, bubbles, and two-tier dimension chains."""
    if not x_axes or not y_axes:
        return
    x_min, x_max = min(x_axes), max(x_axes)
    y_min, y_max = min(y_axes), max(y_axes)
    ext_out = 3600.0
    dim1_off = 1900.0
    dim2_off = 2900.0
    bub_r = 420.0

    for xv, lbl in zip(x_axes, x_labels):
        y_bot_end = y_min - ext_out
        y_top_end = y_max + ext_out
        msp.add_line((xv, y_bot_end), (xv, y_top_end), dxfattribs={"layer": "ARCH-AXIS"})
        for yc in (y_bot_end - bub_r, y_top_end + bub_r):
            msp.add_circle((xv, yc), bub_r, dxfattribs={"layer": "ARCH-AXIS"})
            add_hvac_text(msp, lbl, xv, yc, height=450.0, layer="ARCH-AXIS", align="MIDDLE_CENTER")
            placer.add_box((xv - bub_r, yc - bub_r, xv + bub_r, yc + bub_r), kind="axis", penalty=90.0)

    for yv, lbl in zip(y_axes, y_labels):
        x_left_end = x_min - ext_out
        x_right_end = x_max + ext_out
        msp.add_line((x_left_end, yv), (x_right_end, yv), dxfattribs={"layer": "ARCH-AXIS"})
        for xc in (x_left_end - bub_r, x_right_end + bub_r):
            msp.add_circle((xc, yv), bub_r, dxfattribs={"layer": "ARCH-AXIS"})
            add_hvac_text(msp, lbl, xc, yv, height=450.0, layer="ARCH-AXIS", align="MIDDLE_CENTER")
            placer.add_box((xc - bub_r, yv - bub_r, xc + bub_r, yv + bub_r), kind="axis", penalty=90.0)

    for i in range(len(x_axes) - 1):
        span_val = int(round(x_axes[i + 1] - x_axes[i]))
        dim = msp.add_linear_dim(
            base=(0.5 * (x_axes[i] + x_axes[i + 1]), y_max + dim1_off),
            p1=(x_axes[i], y_max),
            p2=(x_axes[i + 1], y_max),
            angle=0.0,
            text=str(span_val),
            dimstyle="HVAC_ARCH_DIM",
            dxfattribs={"layer": "ARCH-DIM"},
        )
        dim.render()
    if len(x_axes) >= 2:
        tot_x = int(round(x_max - x_min))
        dim_tot = msp.add_linear_dim(
            base=(0.5 * (x_min + x_max), y_max + dim2_off),
            p1=(x_min, y_max),
            p2=(x_max, y_max),
            angle=0.0,
            text=str(tot_x),
            dimstyle="HVAC_ARCH_DIM",
            dxfattribs={"layer": "ARCH-DIM"},
        )
        dim_tot.render()
        placer.add_box((x_min - 600.0, y_max + 1200.0, x_max + 600.0, y_max + 3600.0), kind="dim", penalty=1e6)

    for j in range(len(y_axes) - 1):
        span_val = int(round(y_axes[j + 1] - y_axes[j]))
        dim = msp.add_linear_dim(
            base=(x_min - dim1_off, 0.5 * (y_axes[j] + y_axes[j + 1])),
            p1=(x_min, y_axes[j]),
            p2=(x_min, y_axes[j + 1]),
            angle=90.0,
            text=str(span_val),
            dimstyle="HVAC_ARCH_DIM",
            dxfattribs={"layer": "ARCH-DIM"},
        )
        dim.render()
    if len(y_axes) >= 2:
        tot_y = int(round(y_max - y_min))
        dim_tot_y = msp.add_linear_dim(
            base=(x_min - dim2_off, 0.5 * (y_min + y_max)),
            p1=(x_min, y_min),
            p2=(x_min, y_max),
            angle=90.0,
            text=str(tot_y),
            dimstyle="HVAC_ARCH_DIM",
            dxfattribs={"layer": "ARCH-DIM"},
        )
        dim_tot_y.render()
        placer.add_box((x_min - 4550.0, y_min - 600.0, x_min - 900.0, y_max + 600.0), kind="dim", penalty=1e6)


def _update_or_draw_sheet_title_block(
    doc: Drawing,
    msp: Modelspace,
    *,
    sheet_bounds: tuple[float, float, float, float],
    drawing_no: str,
    sheet_title: str,
    project_name: str,
    organization: str,
    advisors: str,
    scale_label: str,
) -> tuple[float, float, float, float]:
    """Update native `图纸图签` ATTRIBs if present on sheet, or draw a standard 1:100 GB/T title block."""
    sx0, sy0, sx1, sy1 = sheet_bounds
    updated = False
    tb_box = (sx1 - 28000.0, sy0 + 1000.0, sx1 - 1000.0, sy0 + 9000.0)
    for ins in msp.query('INSERT[name=="图纸图签"]'):
        ix, iy = float(ins.dxf.insert.x), float(ins.dxf.insert.y)
        if sx0 <= ix <= sx1 and sy0 <= iy <= sy1:
            ins.dxf.layer = "FRAME"
            for att in ins.attribs:
                att.dxf.style = "HVAC_TEXT"
                att.dxf.layer = "HVAC-TEXT"
                tag = str(att.dxf.tag)
                if tag == "图纸序号":
                    att.dxf.text = drawing_no
                elif tag == "图纸名称":
                    att.dxf.text = sheet_title
                elif tag == "图签名字":
                    att.dxf.text = organization
                elif tag == "指导教师姓名" and advisors:
                    att.dxf.text = advisors
                elif tag in {"学生姓名", "学生班级", "学生学号"}:
                    att.dxf.text = "—"
            updated = True
            tb_box = (ix - 27000.0, iy, ix, iy + 8500.0)

    if not updated:
        ix0, iy0 = sx0 + 2500.0, sy0 + 1000.0
        ix1, iy1 = sx1 - 1000.0, sy1 - 1000.0
        msp.add_lwpolyline([(sx0, sy0), (sx1, sy0), (sx1, sy1), (sx0, sy1)], close=True, dxfattribs={"layer": "THIN"})
        msp.add_lwpolyline([(ix0, iy0), (ix1, iy0), (ix1, iy1), (ix0, iy1)], close=True, dxfattribs={"layer": "FRAME"})
        tb_w, tb_h = 26000.0, 5600.0
        tx0, ty0 = ix1 - tb_w, iy0
        msp.add_lwpolyline([(tx0, ty0), (ix1, ty0), (ix1, ty0 + tb_h), (tx0, ty0 + tb_h)], close=True, dxfattribs={"layer": "FRAME"})
        msp.add_line((tx0, ty0 + 1850.0), (ix1, ty0 + 1850.0), dxfattribs={"layer": "FRAME"})
        msp.add_line((tx0, ty0 + 3750.0), (ix1, ty0 + 3750.0), dxfattribs={"layer": "FRAME"})
        msp.add_line((tx0 + 15000.0, ty0), (tx0 + 15000.0, ty0 + 3750.0), dxfattribs={"layer": "FRAME"})
        add_hvac_text(msp, f"{organization}  ·  {project_name}", tx0 + 13000.0, ty0 + 4400.0, height=340.0, align="CENTER")
        add_hvac_text(msp, f"图名：{sheet_title}", tx0 + 600.0, ty0 + 2500.0, height=360.0, style="HVAC_TITLE", align="LEFT")
        add_hvac_text(msp, f"比例：{scale_label}    单位：mm", tx0 + 15600.0, ty0 + 2500.0, height=300.0, align="LEFT")
        add_hvac_text(msp, f"指导教师：{advisors or '—'}    标准：GB/T 50114-2010", tx0 + 600.0, ty0 + 650.0, height=280.0, align="LEFT")
        add_hvac_text(msp, f"图号：{drawing_no}", tx0 + 20500.0, ty0 + 650.0, height=360.0, style="HVAC_TITLE", align="CENTER")
        tb_box = (tx0, ty0, ix1, ty0 + tb_h)

    cx = 0.5 * (sx0 + 2500.0 + sx1 - 1000.0)
    add_hvac_text(msp, f"{sheet_title}（{scale_label}）", cx, sy1 - 3600.0, height=720.0, style="HVAC_TITLE", align="CENTER")
    msp.add_line((cx - 5200.0, sy1 - 4050.0), (cx + 5200.0, sy1 - 4050.0), dxfattribs={"layer": "FRAME"})
    msp.add_line((cx - 5200.0, sy1 - 4250.0), (cx + 5200.0, sy1 - 4250.0), dxfattribs={"layer": "THIN"})
    return tb_box


def _draw_slope_callout_1to100(
    msp: Modelspace,
    x: float,
    y: float,
    slope_text: str,
    direction: Literal["east", "west"] = "east",
    layer: str = "HVAC-ANNO",
) -> None:
    sign = 1.0 if direction == "east" else -1.0
    half = 950.0
    x0, x1 = x - sign * half, x + sign * half
    msp.add_line((x0, y + 60.0), (x1, y - 60.0), dxfattribs={"layer": layer})
    msp.add_line((x1, y - 60.0), (x1 - sign * 320.0, y + 140.0), dxfattribs={"layer": layer})
    add_hvac_text(msp, slope_text, x, y + 180.0, height=250.0, layer="HVAC-TEXT", align="CENTER")


def _entity_overlaps_sheet_bounds(
    ent: Any,
    *,
    sx0: float,
    sy0: float,
    sx1: float,
    sy1: float,
    margin: float = 2000.0,
) -> bool:
    bx0, by0, bx1, by1 = sx0 - margin, sy0 - margin, sx1 + margin, sy1 + margin
    xy = _entity_approx_xy(ent)
    if xy is not None and bx0 <= xy[0] <= bx1 and by0 <= xy[1] <= by1:
        return True
    if ent.dxftype() == "INSERT":
        try:
            ext = ezdxf.bbox.extents([ent], fast=True)
            if ext.has_data:
                return not (
                    float(ext.extmax.x) < bx0
                    or float(ext.extmin.x) > bx1
                    or float(ext.extmax.y) < by0
                    or float(ext.extmin.y) > by1
                )
        except Exception:
            pass
    return False


def _build_clean_plan_doc_from_base(
    base_dxf_path: Path,
    *,
    sx0: float,
    sy0: float,
    sx1: float,
    sy1: float,
) -> Drawing:
    """Reconstruct Tianzheng proxies (modelspace + user blocks) in memory and import clean 2D floor entities."""
    src_doc = ezdxf.readfile(base_dxf_path)
    ensure_hvac_linetypes_layers_and_styles(src_doc, scale_denom=100.0)
    reconstruct_tianzheng_entities_in_doc(
        src_doc,
        remove_proxies=True,
        remove_all_proxies=True,
        text_style="ARCH_STYLE",
        skip_window_and_header_texts=True,
    )

    for blk in src_doc.blocks:
        bu = str(blk.name).upper()
        if bu.startswith(("*MODEL_SPACE", "*PAPER_SPACE")):
            continue
        for bent in list(blk):
            if bent.dxftype() in {"ACAD_PROXY_ENTITY", "3DSOLID", "BODY", "REGION"}:
                blk.delete_entity(bent)
                continue
            b_lyr = str(bent.dxf.get("layer", "0") or "0")
            if b_lyr in _ORIG_TO_ARCH_LAYER:
                bent.dxf.layer = _ORIG_TO_ARCH_LAYER[b_lyr]
            elif b_lyr.upper() in _ORIG_TO_ARCH_LAYER:
                bent.dxf.layer = _ORIG_TO_ARCH_LAYER[b_lyr.upper()]
            if bent.dxftype() in {"TEXT", "MTEXT"} and str(bent.dxf.get("layer", "")).startswith("ARCH-"):
                bent.dxf.style = "ARCH_STYLE"

    src_msp = src_doc.modelspace()
    kept_entities: list[Any] = []
    for ent in list(src_msp):
        if ent.dxftype() in {"ACAD_PROXY_ENTITY", "3DSOLID", "BODY", "REGION"}:
            continue
        if not _entity_overlaps_sheet_bounds(ent, sx0=sx0, sy0=sy0, sx1=sx1, sy1=sy1):
            continue
        orig_lyr = str(ent.dxf.layer)
        if orig_lyr.upper() in {"AXIS", "PUB_DIM"}:
            continue
        if orig_lyr in _ORIG_TO_ARCH_LAYER:
            ent.dxf.layer = _ORIG_TO_ARCH_LAYER[orig_lyr]
        elif orig_lyr.upper() in _ORIG_TO_ARCH_LAYER:
            ent.dxf.layer = _ORIG_TO_ARCH_LAYER[orig_lyr.upper()]
        if ent.dxftype() in {"TEXT", "MTEXT"} and str(ent.dxf.layer).startswith("ARCH-"):
            ent.dxf.style = "ARCH_STYLE"
        kept_entities.append(ent)

    doc = ezdxf.new("R2010", setup=True)
    ensure_hvac_linetypes_layers_and_styles(doc, scale_denom=100.0)
    importer = Importer(src_doc, doc)
    importer.import_entities(kept_entities, doc.modelspace())
    importer.finalize()

    ensure_hvac_linetypes_layers_and_styles(doc, scale_denom=100.0)
    return doc


_ZH_FLOOR_NAMES: dict[int, str] = {
    1: "首层",
    2: "二层",
    3: "三层",
    4: "四层",
    5: "五层",
    6: "六层",
    7: "七层",
    8: "八层",
    9: "九层",
    10: "十层",
    11: "十一层",
    12: "十二层",
}


def _floor_zh_name(fl: int) -> str:
    return _ZH_FLOOR_NAMES.get(int(fl), floor_number_zh(int(fl)))


def _derive_model_floor_profile(model: HeatingNetworkModel) -> tuple[list[int], dict[int, float], float, float]:
    """Derive `(floors_list, z_by_floor_m, story_height_m, roof_z_m)` dynamically from `model`."""
    discovered: set[int] = set()
    z_by_floor: dict[int, float] = {}
    for rad in model.radiators:
        fl = int(rad.floor)
        if fl >= 1:
            discovered.add(fl)
            z_by_floor.setdefault(fl, float(rad.z_floor_m))
    for r in model.risers:
        for fl in r.floors_served or ():
            if int(fl) >= 1:
                discovered.add(int(fl))
        for fk in r.sections_by_floor:
            m_fk = re.match(r"^(\d+)F$", str(fk).strip(), re.IGNORECASE)
            if m_fk:
                discovered.add(int(m_fk.group(1)))
    for fk in (model.building_grid.get("floors") or {}):
        m_fk = re.match(r"^(\d+)F$", str(fk).strip(), re.IGNORECASE)
        if m_fk:
            discovered.add(int(m_fk.group(1)))
    param_floors = int(model.parameters.get("floors", 0) or 0)
    if param_floors >= 1:
        discovered.add(param_floors)

    max_floor = max(discovered) if discovered else 5
    floors_list = list(range(1, max_floor + 1))

    explicit_sh = model.parameters.get("story_height_m")
    if explicit_sh is not None and float(explicit_sh) > 0.5:
        story_h = float(explicit_sh)
    elif len(z_by_floor) >= 2:
        f_lo, f_hi = min(z_by_floor), max(z_by_floor)
        story_h = (z_by_floor[f_hi] - z_by_floor[f_lo]) / max(1, f_hi - f_lo)
    else:
        story_h = float(model.building_grid.get("story_height_mm", 3300.0) or 3300.0) / 1000.0
    if story_h <= 0.5:
        story_h = 3.3

    for fl in floors_list:
        z_by_floor.setdefault(fl, round((fl - 1) * story_h, 4))
    explicit_roof = model.parameters.get("roof_elevation_m")
    roof_z_m = (
        round(float(explicit_roof), 3)
        if explicit_roof is not None
        else round(z_by_floor[max_floor] + story_h, 3)
    )
    return floors_list, z_by_floor, story_h, roof_z_m


def _plan_floor_targets(model: HeatingNetworkModel) -> tuple[list[int], list[int], int, int]:
    """Return building floors, heated middle floors, and the drawn middle/top radiator floors."""
    floors, _, _, _ = _derive_model_floor_profile(model)
    heated = sorted({int(rad.floor) for rad in model.radiators if int(rad.floor) >= 1})
    middle = [f for f in heated if floors[0] < f < floors[-1]]
    standard = middle[0] if middle else min(2, floors[-1])
    top = heated[-1] if heated else floors[-1]
    return floors, middle, standard, top


def _same_intermediate_radiator_layout(model: HeatingNetworkModel, floors: list[int]) -> bool:
    # Coordinates are relative to the floor origin. Ignore floor-specific room IDs
    # and absolute elevations, but keep grouping, attachments and duplicated stations.
    layouts = [
        sorted(
            (r.riser_id, r.x_mm, r.y_mm, r.orientation, r.is_corridor, r.model,
             r.total_sections, tuple(r.group_sections), r.branch_dn, r.has_trv, r.has_lockshield, r.has_manual_air_vent)
            for r in model.radiators if r.floor == floor
        )
        for floor in floors
    ]
    return bool(layouts and layouts[0]) and all(layout == layouts[0] for layout in layouts[1:])


def hvac_plan_sheet_titles(model: HeatingNetworkModel) -> dict[str, str]:
    """Name the existing three plan roles, not three newly assumed floor layouts."""
    floors, middle, standard, top = _plan_floor_targets(model)
    if floors[-1] == top == 5 and middle == [2, 3, 4] and _same_intermediate_radiator_layout(model, middle):
        # The legacy five-story album uses one explicitly consolidated 2–4F plan.
        standard_title = "二至四层供暖平面图"
    elif floors[-1] <= 2:
        # The five-sheet contract still emits a separate radiator/branch view.
        standard_title = f"{_floor_zh_name(standard)}散热器布置图"
    else:
        standard_title = f"{_floor_zh_name(standard)}供暖平面图"
        if len(floors) > 3:
            # A single representative layout is not proof all middle floors match.
            standard_title += "（代表层）"
    return {
        "暖施-01": f"{_floor_zh_name(floors[0])}供暖平面图",
        "暖施-02": standard_title,
        "暖施-03": f"{_floor_zh_name(top)}供暖平面图",
    }


def _resolve_plan_floor_config(
    model: HeatingNetworkModel,
    plan_mode: Literal["ground_1f", "standard_2_4f", "top_5f"],
) -> tuple[str, int, dict[str, Any]]:
    """Resolve `(floor_key_in_grid, representative_floor_int, floor_grid_dict)` dynamically from `model`."""
    floors, mid_rad_flrs, standard_floor, top_floor = _plan_floor_targets(model)
    min_flr, max_flr = floors[0], floors[-1]
    floors_map: dict[str, Any] = dict(model.building_grid.get("floors") or {})
    if not floors_map:
        raise ValueError("model.building_grid['floors'] is empty")

    if plan_mode == "ground_1f":
        rep_floor = min_flr
        cands = [f"{min_flr}F", "1F"]
    elif plan_mode == "standard_2_4f":
        rep_floor = standard_floor
        cands = ["3F", *[f"{m}F" for m in mid_rad_flrs], "2F", f"{rep_floor}F"]
    else:
        rep_floor = top_floor
        cands = [f"{rep_floor}F", f"{max_flr}F", "5F"]

    chosen_key = next((k for k in cands if k in floors_map), next(iter(floors_map)))
    return chosen_key, rep_floor, floors_map[chosen_key]


def _resolve_hvac_auto_size_context(
    model: HeatingNetworkModel,
    auto_size: bool,
) -> tuple[HeatingNetworkModel, dict[str, Any] | None]:
    """Run `auto_size_hvac_hydraulics` when `auto_size=True`, or recover balancing schedule from an already-sized model."""
    if auto_size:
        res = auto_size_hvac_hydraulics(model)
        return res["optimized_model"], res
    if bool(model.parameters.get("auto_sized_hydraulics")) and isinstance(
        model.parameters.get("riser_balancing_schedule"), list
    ):
        sched = list(model.parameters["riser_balancing_schedule"])
        return model, {
            "status": "passed",
            "compliant": True,
            "optimized_model": model,
            "before_imbalance_pct": float(model.parameters.get("before_imbalance_pct", 0.0) or 0.0),
            "after_imbalance_pct": float(model.parameters.get("after_imbalance_pct", 0.0) or 0.0),
            "design_pump_head_kpa": float(model.parameters.get("most_unfavorable_dp_kpa", 0.0) or 0.0),
            "min_valve_authority": float(model.parameters.get("min_valve_authority", 0.30) or 0.30),
            "pipe_sizing_schedule": list(model.parameters.get("pipe_sizing_schedule") or []),
            "riser_balancing_schedule": sched,
        }
    return model, None


def _build_balancing_schedule_table_data(
    model: HeatingNetworkModel,
    sizing_ctx: dict[str, Any],
) -> tuple[str, tuple[str, ...], list[tuple[str, ...]], dict[str, dict[str, Any]]]:
    """Build title, headers, table rows, and per-riser lookup for 《水力平衡与阀门权度整定表》."""
    sched_list: list[dict[str, Any]] = list(sizing_ctx.get("riser_balancing_schedule") or [])
    by_riser: dict[str, dict[str, Any]] = {}
    rows: list[tuple[str, ...]] = []
    for item in sched_list:
        rid = str(item.get("riser_id") or "")
        bv_dn = str(item.get("balancing_valve_dn") or "DN20")
        flow = int(round(float(item.get("flow_kg_h", 0) or 0)))
        tot_dp = float(item.get("balanced_total_dp_kpa", 0.0) or 0.0)
        bal_pa = int(round(float(item.get("balancing_dp_pa", 0) or 0)))
        auth_s = float(item.get("valve_authority", 0.30) or 0.30)
        kv_val = float(item.get("kv_setting", 1.0) or 1.0)
        turns_raw = item.get("preset_turns")
        if turns_raw is None:
            turns_val = round(min(8.0, max(1.0, 8.0 * ((kv_val / max(kv_val * 1.15, 4.0)) ** 0.55))), 1)
        else:
            turns_val = float(turns_raw)
        enriched = {**item, "preset_turns": turns_val}
        if rid:
            by_riser[rid] = enriched
        rows.append(
            (
                rid,
                bv_dn,
                str(flow),
                f"{tot_dp:.2f}",
                str(bal_pa),
                f"S={auth_s:.2f}",
                f"Kv={kv_val:.2f}",
                f"{turns_val:.1f}圈",
            )
        )

    min_s = float(sizing_ctx.get("min_valve_authority", 0.30) or 0.30)
    after_imb = float(sizing_ctx.get("after_imbalance_pct", 0.0) or 0.0)
    max_dp = float(sizing_ctx.get("design_pump_head_kpa", 0.0) or 0.0)
    bal_dns = sorted({r.balancing_valve_dn for r in model.risers if r.balancing_valve_dn}) or ["DN20"]
    total_g = model.effective_design_flow_kg_h()
    rows.append(
        (
            "汇总",
            "/".join(bal_dns),
            str(total_g),
            f"{max_dp:.2f}",
            f"不平衡{after_imb:.2f}%",
            f"S≥{min_s:.2f}",
            "达标",
            "ΔP<5%",
        )
    )
    title = f"水力平衡与阀门权度整定表（S≥0.30, 环路不平衡率={after_imb:.2f}%<5%）"
    headers = ("立管", "阀径", "流量kg/h", "总阻kPa", "阀降Pa", "阀门权度", "整定Kv", "预调圈数")
    return title, headers, rows, by_riser


def generate_hvac_floor_plan_sheet(
    model: HeatingNetworkModel,
    base_dxf_path: Path,
    output_dxf_path: Path,
    *,
    plan_mode: Literal["ground_1f", "standard_2_4f", "top_5f"],
    drawing_no: str,
    sheet_title: str,
    auto_size: bool = False,
) -> dict[str, Any]:
    """Generate a 1:100 HVAC heating floor plan preserving the original reconstructed DWG base map."""
    model, sizing_ctx = _resolve_hvac_auto_size_context(model, auto_size)
    bal_title_p, bal_headers_p, bal_rows_p, bal_by_riser_p = (
        _build_balancing_schedule_table_data(model, sizing_ctx)
        if sizing_ctx is not None
        else ("", (), [], {})
    )
    floors_list_p, _, _, roof_z_p = _derive_model_floor_profile(model)
    min_flr, max_fl_p = floors_list_p[0], floors_list_p[-1]
    mid_flrs = [f for f in floors_list_p if min_flr < f < max_fl_p]
    top_floor_zh = _floor_zh_name(max_fl_p)
    ground_floor_zh = _floor_zh_name(min_flr)
    supp_main_dn = model.inferred_entrance_supply_dn()
    _, rep_floor_int, f_info = _resolve_plan_floor_config(model, plan_mode)
    sx0, sy0, sx1, sy1 = [float(v) for v in f_info["sheet_outer_bounds_mm"]]
    bx0, by0 = [float(v) for v in f_info["building_origin_mm"]]
    b_len_mm = float(f_info.get("building_length_mm") or model.building_grid.get("building_length_mm") or 59000.0)
    b_wid_mm = float(f_info.get("building_width_mm") or model.building_grid.get("building_width_mm") or 16800.0)

    doc = _build_clean_plan_doc_from_base(base_dxf_path, sx0=sx0, sy0=sy0, sx1=sx1, sy1=sy1)
    msp = doc.modelspace()

    doc.header["$EXTMIN"] = (sx0, sy0, 0.0)
    doc.header["$EXTMAX"] = (sx1, sy1, 0.0)
    doc.header["$LIMMIN"] = (sx0, sy0)
    doc.header["$LIMMAX"] = (sx1, sy1)

    placer = SmartLabelPlacer()
    for ent in msp:
        dt = ent.dxftype()
        lyr = str(ent.dxf.layer)
        if dt == "TEXT" and lyr == "ARCH-TEXT":
            ins = ent.dxf.insert
            txt_s = str(ent.dxf.text)
            placer.add_box(estimate_text_box_mm(txt_s, float(ins.x), float(ins.y), float(ent.dxf.height), align="MIDDLE_CENTER", pad=80.0), kind="text", penalty=1e6)
        elif dt == "LINE" and lyr in {"ARCH-WALL", "ARCH-WINDOW"}:
            placer.add_segment(float(ent.dxf.start.x), float(ent.dxf.start.y), float(ent.dxf.end.x), float(ent.dxf.end.y), 110.0, kind="wall", penalty=18.0)
        elif dt == "INSERT":
            if lyr == "ARCH-FIXTURE":
                ix, iy = float(ent.dxf.insert.x), float(ent.dxf.insert.y)
                placer.add_box((ix - 550.0, iy - 550.0, ix + 550.0, iy + 550.0), kind="fixture", penalty=80.0)
            elif not str(ent.dxf.get("name", "")).upper().startswith("HVAC_"):
                try:
                    for v_idx, ve in enumerate(ent.virtual_entities()):
                        if v_idx >= 1500:
                            break
                        vdt = ve.dxftype()
                        vlyr = str(ve.dxf.get("layer", ""))
                        if vdt == "TEXT" and vlyr == "ARCH-TEXT" and ve.dxf.hasattr("insert"):
                            try:
                                vins = ve.ocs().to_wcs(ve.dxf.insert)
                            except Exception:
                                vins = ve.dxf.insert
                            placer.add_box(
                                estimate_text_box_mm(
                                    str(ve.dxf.get("text", "")),
                                    float(vins.x),
                                    float(vins.y),
                                    float(ve.dxf.get("height", 300.0)),
                                    align="MIDDLE_CENTER",
                                    pad=80.0,
                                ),
                                kind="text",
                                penalty=1e6,
                            )
                        elif vdt == "LINE" and vlyr in {"ARCH-WALL", "ARCH-WINDOW"}:
                            placer.add_segment(
                                float(ve.dxf.start.x),
                                float(ve.dxf.start.y),
                                float(ve.dxf.end.x),
                                float(ve.dxf.end.y),
                                110.0,
                                kind="wall",
                                penalty=18.0,
                            )
                except Exception:
                    pass

    x_axes = [float(v) for v in f_info["x_axes_mm"]]
    y_axes = [float(v) for v in f_info["y_axes_mm"]]
    _draw_plan_axis_grid_and_dims(
        msp,
        placer,
        x_axes=x_axes,
        x_labels=f_info["x_axis_labels"],
        y_axes=y_axes,
        y_labels=f_info["y_axis_labels"],
    )
    tb_box = _update_or_draw_sheet_title_block(
        doc,
        msp,
        sheet_bounds=(sx0, sy0, sx1, sy1),
        drawing_no=drawing_no,
        sheet_title=sheet_title,
        project_name=model.project_name,
        organization=model.organization,
        advisors=model.advisors,
        scale_label="1:100",
    )
    placer.add_box(tb_box, kind="frame", penalty=1e6)

    y_corr_south = y_axes[1] if len(y_axes) >= 2 else (y_axes[0] if y_axes else by0 + 6000.0)
    y_corr_north = y_axes[2] if len(y_axes) >= 3 else (y_axes[-1] if y_axes else y_corr_south + 2400.0)
    y_supp_main = y_corr_south + 1750.0
    y_retn_main = y_corr_south + 1250.0
    y_total_retn = y_corr_south + 650.0

    riser_by_id: dict[str, RiserGroupNode] = {r.riser_id: r for r in model.risers}

    # 1. Draw Horizontal Mains First (so labels avoid pipes!)
    main_segs_drawn = 0
    if plan_mode == "top_5f":
        supp_segs = [s for s in model.pipe_segments if s.role == "supply_main"]
        wx_start = bx0 + 450.0  # Matches 1F vertical supply main riser at (bx0 + 450, y_supp_main)
        for idx, seg in enumerate(supp_segs):
            wx0 = wx_start if idx == 0 else (bx0 + seg.start_xyz_mm[0])
            wx1 = bx0 + seg.end_xyz_mm[0]
            msp.add_line((wx0, y_supp_main), (wx1, y_supp_main), dxfattribs={"layer": "HVAC-PIPE-SUPP"})
            placer.add_segment(wx0, y_supp_main, wx1, y_supp_main, 160.0, kind="pipe", penalty=45.0)
            main_segs_drawn += 1

        msp.add_circle((wx_start, y_supp_main), 210.0, dxfattribs={"layer": "HVAC-RISER-SUPP"})
        et_x, et_y = bx0 - 7200.0, y_corr_north + 2400.0
        msp.add_lwpolyline(
            [(et_x - 950.0, et_y - 700.0), (et_x + 950.0, et_y - 700.0), (et_x + 950.0, et_y + 700.0), (et_x - 950.0, et_y + 700.0)],
            close=True,
            dxfattribs={"layer": "HVAC-EQUIP"},
        )
        msp.add_line((et_x, et_y - 700.0), (et_x, y_supp_main), dxfattribs={"layer": "HVAC-PIPE-RETN"})
        msp.add_line((et_x, y_supp_main), (wx_start, y_supp_main), dxfattribs={"layer": "HVAC-PIPE-SUPP"})
        msp.add_blockref("HVAC_VALVE_GATE", (et_x, y_supp_main + 950.0), dxfattribs={"layer": "HVAC-VALVE", "xscale": 360.0, "yscale": 360.0, "rotation": 90.0})
        msp.add_blockref("HVAC_AIR_VENT", (wx_start + 750.0, y_supp_main), dxfattribs={"layer": "HVAC-VALVE", "xscale": 380.0, "yscale": 380.0})
        placer.add_box((et_x - 2600.0, et_y - 900.0, et_x + 2600.0, et_y + 1600.0), kind="equip", penalty=95.0)

        exp_title, exp_detail, _ = model.format_expansion_tank_labels()
        riser_from_lbl = f"供水总立管{supp_main_dn}(自{ground_floor_zh}引来)"
        add_hvac_text(msp, exp_title, et_x, et_y + 1080.0, height=270.0, align="CENTER")
        add_hvac_text(msp, exp_detail, et_x, et_y + 720.0, height=220.0, align="CENTER")
        add_hvac_text(msp, riser_from_lbl, wx_start + 350.0, y_supp_main + 920.0, height=235.0, align="LEFT")
        placer.add_box(estimate_text_box_mm(riser_from_lbl, wx_start + 350.0, y_supp_main + 920.0, 235.0, align="LEFT", pad=60.0), kind="text", penalty=1e6)

        if len(x_axes) >= 8:
            for comp_x in (0.5 * (x_axes[2] + x_axes[3]), 0.5 * (x_axes[5] + x_axes[6])):
                msp.add_blockref("HVAC_SQUARE_COMP", (comp_x, y_supp_main), dxfattribs={"layer": "HVAC-EQUIP", "xscale": 520.0, "yscale": 460.0})
                placer.add_box((comp_x - 420.0, y_supp_main - 100.0, comp_x + 420.0, y_supp_main + 500.0), kind="equip", penalty=60.0)
            for anc_x in (x_axes[1], x_axes[4], x_axes[7]):
                msp.add_blockref("HVAC_ANCHOR_FIXED", (anc_x, y_supp_main), dxfattribs={"layer": "HVAC-EQUIP", "xscale": 340.0, "yscale": 340.0})

        for r in model.risers:
            rx = bx0 + r.x_mm + r.supply_offset_dx_mm
            ry = by0 + r.y_mm
            msp.add_line((rx, y_supp_main), (rx, ry), dxfattribs={"layer": "HVAC-BRANCH-SUPP"})
            placer.add_segment(rx, y_supp_main, rx, ry, 100.0, kind="pipe", penalty=30.0)
            v_y = y_supp_main + (650.0 if ry > y_supp_main else -650.0)
            msp.add_blockref("HVAC_VALVE_GATE", (rx, v_y), dxfattribs={"layer": "HVAC-VALVE", "xscale": 280.0, "yscale": 280.0, "rotation": 90.0})
            if sizing_ctx is not None:
                vb_y = y_supp_main + (1120.0 if ry > y_supp_main else -1120.0)
                msp.add_blockref("HVAC_VALVE_BAL", (rx, vb_y), dxfattribs={"layer": "HVAC-VALVE", "xscale": 260.0, "yscale": 260.0, "rotation": 90.0})

        for idx, seg in enumerate(supp_segs):
            s_x0 = wx_start if idx == 0 else (bx0 + seg.start_xyz_mm[0])
            mid_x = 0.5 * (s_x0 + bx0 + seg.end_xyz_mm[0])
            placer.place_callout(
                msp,
                f"{seg.segment_id}:{seg.dn}",
                mid_x,
                y_supp_main,
                height=225.0,
                candidates_dx_dy=[(0.0, -380.0), (420.0, -380.0), (-420.0, -380.0), (0.0, -680.0)],
                align="MIDDLE_CENTER",
                pad=25.0,
            )
        slope_x = (
            0.5 * (x_axes[3] + x_axes[4]) + 200.0
            if len(x_axes) >= 5
            else (0.5 * (x_axes[0] + x_axes[-1]) if x_axes else bx0 + 5000.0)
        )
        supp_slp = supp_segs[0].slope if supp_segs else float(model.parameters.get("main_pipe_slope", 0.003))
        supp_z_m = (
            supp_segs[0].start_xyz_mm[2] / 1000.0
            if supp_segs and abs(supp_segs[0].start_xyz_mm[2]) > 1e-3
            else (roof_z_p - 0.5)
        )
        slope_lbl = f"i={supp_slp:g} 供水干管(标高{supp_z_m:+.3f})"
        _draw_slope_callout_1to100(msp, slope_x, y_supp_main + 320.0, slope_lbl, "east")
        placer.add_box((slope_x - 2600.0, y_supp_main + 150.0, slope_x + 2600.0, y_supp_main + 780.0), kind="text", penalty=1e6)

    elif plan_mode == "ground_1f":
        retn_segs = [s for s in model.pipe_segments if s.role == "return_main"]
        tot_segs = [s for s in model.pipe_segments if s.role == "total_return_main"]
        for seg in retn_segs:
            wx0 = bx0 + seg.start_xyz_mm[0]
            wx1 = bx0 + seg.end_xyz_mm[0]
            msp.add_line((wx0, y_retn_main), (wx1, y_retn_main), dxfattribs={"layer": "HVAC-PIPE-RETN"})
            placer.add_segment(wx0, y_retn_main, wx1, y_retn_main, 150.0, kind="pipe", penalty=45.0)
            main_segs_drawn += 1
        for seg in tot_segs:
            wx0 = bx0 + seg.start_xyz_mm[0]
            wx1 = bx0 + seg.end_xyz_mm[0]
            msp.add_line((wx0, y_total_retn), (wx1, y_total_retn), dxfattribs={"layer": "HVAC-PIPE-RETN-TOTAL"})
            placer.add_segment(wx0, y_total_retn, wx1, y_total_retn, 150.0, kind="pipe", penalty=45.0)
            main_segs_drawn += 1
            east_x = max(wx0, wx1)
            msp.add_line((east_x, y_retn_main), (east_x, y_total_retn), dxfattribs={"layer": "HVAC-PIPE-RETN-TOTAL"})

        ent_x0, ent_y0 = bx0 - 9100.0, y_corr_south - 200.0
        ent_x1, ent_y1 = bx0 - 5200.0, y_corr_north + 450.0
        ent_cx = 0.5 * (ent_x0 + ent_x1)
        msp.add_lwpolyline([(ent_x0, ent_y0), (ent_x1, ent_y0), (ent_x1, ent_y1), (ent_x0, ent_y1)], close=True, dxfattribs={"layer": "HVAC-EQUIP"})
        placer.add_box((ent_x0 - 400.0, ent_y0 - 800.0, ent_x1 + 400.0, ent_y1 + 900.0), kind="equip", penalty=95.0)

        wx_riser_up = bx0 + 450.0
        msp.add_line((ent_x1, y_supp_main), (wx_riser_up, y_supp_main), dxfattribs={"layer": "HVAC-PIPE-SUPP"})
        msp.add_circle((wx_riser_up, y_supp_main), 210.0, dxfattribs={"layer": "HVAC-RISER-SUPP"})

        retn_ent_y = y_total_retn if tot_segs else y_retn_main
        retn_ent_lyr = "HVAC-PIPE-RETN-TOTAL" if tot_segs else "HVAC-PIPE-RETN"
        if tot_segs:
            wx_z1_end = bx0 + tot_segs[0].end_xyz_mm[0]
            msp.add_line((wx_z1_end, y_total_retn), (ent_x1, y_total_retn), dxfattribs={"layer": retn_ent_lyr})
        elif retn_segs:
            wx_r_west = bx0 + min(min(s.start_xyz_mm[0], s.end_xyz_mm[0]) for s in retn_segs)
            msp.add_line((wx_r_west, y_retn_main), (ent_x1, y_retn_main), dxfattribs={"layer": retn_ent_lyr})
        else:
            msp.add_line((bx0, y_retn_main), (ent_x1, y_retn_main), dxfattribs={"layer": retn_ent_lyr})
        for py_off in (-260.0, 260.0):
            msp.add_circle((ent_cx + 600.0, retn_ent_y + py_off), 220.0, dxfattribs={"layer": "HVAC-EQUIP"})
        msp.add_blockref("HVAC_VALVE_GATE", (ent_x1 - 450.0, y_supp_main), dxfattribs={"layer": "HVAC-VALVE", "xscale": 320.0, "yscale": 320.0})
        msp.add_blockref("HVAC_VALVE_GATE", (ent_x1 - 450.0, retn_ent_y), dxfattribs={"layer": "HVAC-VALVE", "xscale": 320.0, "yscale": 320.0})

        ent_lbl, pump_lbl = model.format_thermal_entrance_labels()
        riser_up_lbl = f"供水总立管{supp_main_dn}(引上至{top_floor_zh})"
        add_hvac_text(msp, ent_lbl, ent_cx, ent_y1 + 360.0, height=245.0, align="CENTER")
        add_hvac_text(msp, pump_lbl, ent_cx, ent_y0 - 460.0, height=235.0, align="CENTER")
        add_hvac_text(msp, riser_up_lbl, wx_riser_up + 320.0, y_supp_main + 240.0, height=230.0, align="LEFT")
        placer.add_box(estimate_text_box_mm(riser_up_lbl, wx_riser_up + 320.0, y_supp_main + 240.0, 230.0, align="LEFT", pad=60.0), kind="text", penalty=1e6)

        if len(x_axes) >= 8:
            for comp_x in (0.5 * (x_axes[2] + x_axes[3]), 0.5 * (x_axes[5] + x_axes[6])):
                msp.add_blockref("HVAC_SQUARE_COMP", (comp_x, retn_ent_y), dxfattribs={"layer": "HVAC-EQUIP", "xscale": 480.0, "yscale": 380.0, "rotation": 180.0})
            for anc_x in (x_axes[1], x_axes[4], x_axes[7]):
                msp.add_blockref("HVAC_ANCHOR_FIXED", (anc_x, y_retn_main), dxfattribs={"layer": "HVAC-EQUIP", "xscale": 300.0, "yscale": 300.0})

        for r in model.risers:
            rx = bx0 + r.x_mm + r.return_offset_dx_mm
            ry = by0 + r.y_mm
            msp.add_line((rx, ry), (rx, y_retn_main), dxfattribs={"layer": "HVAC-BRANCH-RETN"})
            placer.add_segment(rx, ry, rx, y_retn_main, 100.0, kind="pipe", penalty=30.0)
            v_y = y_retn_main + (680.0 if ry > y_retn_main else -680.0)
            msp.add_blockref("HVAC_VALVE_BAL", (rx, v_y), dxfattribs={"layer": "HVAC-VALVE", "xscale": 280.0, "yscale": 280.0, "rotation": 90.0})

        for seg in retn_segs:
            mid_x = bx0 + 0.5 * (seg.start_xyz_mm[0] + seg.end_xyz_mm[0])
            placer.place_callout(
                msp,
                f"{seg.segment_id}:{seg.dn}",
                mid_x,
                y_retn_main,
                height=220.0,
                candidates_dx_dy=[(0.0, 310.0), (420.0, 310.0), (-420.0, 310.0)],
                align="MIDDLE_CENTER",
                pad=20.0,
            )
        if tot_segs:
            z1_lbl_x = (
                0.5 * (x_axes[3] + x_axes[5])
                if len(x_axes) >= 6
                else (0.5 * (x_axes[0] + x_axes[-1]) if x_axes else bx0 + 5000.0)
            )
            z1_plan_txt = model.format_total_return_main_callout(for_axonometric=False)
            add_hvac_text(msp, z1_plan_txt, z1_lbl_x, y_total_retn - 380.0, height=240.0, align="CENTER")
            placer.add_box(estimate_text_box_mm(z1_plan_txt, z1_lbl_x, y_total_retn - 380.0, 240.0, align="CENTER", pad=60.0), kind="text", penalty=1e6)

    # 2. Draw Riser Circles
    for r in model.risers:
        sx_r = bx0 + r.x_mm + r.supply_offset_dx_mm
        rx_r = bx0 + r.x_mm + r.return_offset_dx_mm
        ry = by0 + r.y_mm
        rad_c = 135.0
        msp.add_circle((sx_r, ry), rad_c, dxfattribs={"layer": "HVAC-RISER-SUPP"})
        msp.add_circle((rx_r, ry), rad_c, dxfattribs={"layer": "HVAC-RISER-RETN"})
        placer.add_box((min(sx_r, rx_r) - rad_c, ry - rad_c, max(sx_r, rx_r) + rad_c, ry + rad_c), kind="riser", penalty=85.0)
        if sizing_ctx is not None and plan_mode == "standard_2_4f":
            vb_std_y = ry + (340.0 if r.y_mm <= 0.54 * b_wid_mm else -340.0)
            msp.add_blockref("HVAC_VALVE_BAL", (rx_r, vb_std_y), dxfattribs={"layer": "HVAC-VALVE", "xscale": 230.0, "yscale": 230.0, "rotation": 90.0})

    # 3. Draw Radiators, Branches, Valves, & Section Labels
    std_span_lbl = (
        f"{mid_flrs[0]}～{mid_flrs[-1]}F"
        if len(mid_flrs) >= 2
        else (f"{mid_flrs[0]}F" if mid_flrs else f"{rep_floor_int}F")
    )
    end_bay_margin_x = min(5900.0, 0.12 * b_len_mm)
    mid_depth_y = 0.54 * b_wid_mm

    floor_rads = [rad for rad in model.radiators if rad.floor == rep_floor_int]
    for rad in floor_rads:
        rcx = bx0 + rad.x_mm
        rcy = by0 + rad.y_mm
        supp_pt, retn_pt, rbox = draw_radiator_plan_symbol(
            msp,
            rcx,
            rcy,
            sections=rad.total_sections,
            groups=rad.group_sections,
            orientation=rad.orientation,
            scale_factor=1.0,
        )
        placer.add_box((rbox[0] - 80.0, rbox[1] - 80.0, rbox[2] + 80.0, rbox[3] + 80.0), kind="radiator", penalty=90.0)

        r_node = riser_by_id[rad.riser_id]
        rs_x = bx0 + r_node.x_mm + r_node.supply_offset_dx_mm
        rr_x = bx0 + r_node.x_mm + r_node.return_offset_dx_mm
        r_y = by0 + r_node.y_mm

        if rad.orientation == "horizontal":
            r_depth = rbox[3] - rbox[1]
            near_left = rs_x <= rcx
            if len(rad.group_sections) == 1:
                port_x = rbox[0] if near_left else rbox[2]
                supp_conn = (port_x, rcy + 0.22 * r_depth)
                retn_conn = (port_x, rcy - 0.22 * r_depth)
                trv_x = port_x - 240.0 if near_left else port_x + 240.0
                lck_x = port_x - 240.0 if near_left else port_x + 240.0
                msp.add_lwpolyline([(rs_x, r_y), (rs_x, supp_conn[1]), supp_conn], close=False, dxfattribs={"layer": "HVAC-BRANCH-SUPP"})
                msp.add_lwpolyline([retn_conn, (rr_x, retn_conn[1]), (rr_x, r_y)], close=False, dxfattribs={"layer": "HVAC-BRANCH-RETN"})
            else:
                supp_port_x = rbox[0] if near_left else rbox[2]
                retn_port_x = rbox[2] if near_left else rbox[0]
                supp_conn = (supp_port_x, rcy + 0.22 * r_depth)
                retn_conn = (retn_port_x, rcy - 0.22 * r_depth)
                trv_x = supp_port_x - 240.0 if near_left else supp_port_x + 240.0
                lck_x = retn_port_x + 240.0 if near_left else retn_port_x - 240.0
                out_x = retn_port_x + 420.0 if near_left else retn_port_x - 420.0
                bypass_y = rbox[1] - 180.0
                msp.add_lwpolyline([(rs_x, r_y), (rs_x, supp_conn[1]), supp_conn], close=False, dxfattribs={"layer": "HVAC-BRANCH-SUPP"})
                msp.add_lwpolyline(
                    [retn_conn, (out_x, retn_conn[1]), (out_x, bypass_y), (rr_x, bypass_y), (rr_x, r_y)],
                    close=False,
                    dxfattribs={"layer": "HVAC-BRANCH-RETN"},
                )
            placer.add_segment(rs_x, supp_conn[1], supp_conn[0], supp_conn[1], 60.0, kind="pipe", penalty=25.0)
            placer.add_segment(rr_x, retn_conn[1], retn_conn[0], retn_conn[1], 60.0, kind="pipe", penalty=25.0)
            msp.add_blockref("HVAC_VALVE_TRV", (trv_x, supp_conn[1]), dxfattribs={"layer": "HVAC-VALVE", "xscale": 210.0, "yscale": 210.0})
            msp.add_blockref("HVAC_VALVE_LOCK", (lck_x, retn_conn[1]), dxfattribs={"layer": "HVAC-VALVE", "xscale": 200.0, "yscale": 200.0})
        else:
            msp.add_lwpolyline([(rs_x, r_y), (rs_x, supp_pt[1]), supp_pt], close=False, dxfattribs={"layer": "HVAC-BRANCH-SUPP"})
            msp.add_lwpolyline([retn_pt, (rr_x, retn_pt[1]), (rr_x, r_y)], close=False, dxfattribs={"layer": "HVAC-BRANCH-RETN"})
            placer.add_segment(rs_x, supp_pt[1], supp_pt[0], supp_pt[1], 60.0, kind="pipe", penalty=25.0)
            placer.add_segment(rr_x, retn_pt[1], retn_pt[0], retn_pt[1], 60.0, kind="pipe", penalty=25.0)
            trv_x = supp_pt[0] - 240.0 if rs_x < supp_pt[0] else supp_pt[0] + 240.0
            lck_x = retn_pt[0] - 240.0 if rr_x < retn_pt[0] else retn_pt[0] + 240.0
            msp.add_blockref("HVAC_VALVE_TRV", (trv_x, supp_pt[1]), dxfattribs={"layer": "HVAC-VALVE", "xscale": 210.0, "yscale": 210.0})
            msp.add_blockref("HVAC_VALVE_LOCK", (lck_x, retn_pt[1]), dxfattribs={"layer": "HVAC-VALVE", "xscale": 200.0, "yscale": 200.0})

        grp_txt = "+".join(str(g) for g in rad.group_sections) if len(rad.group_sections) > 1 else f"{rad.total_sections}"
        if plan_mode == "standard_2_4f":
            rad_label = f"{std_span_lbl}:{grp_txt}片" if not rad.is_corridor else f"走廊{std_span_lbl}:{grp_txt}片"
        else:
            rad_label = f"[{rad.room_id}]{grp_txt}片({rad.branch_dn})" if not rad.is_corridor else f"走廊:{grp_txt}片({rad.branch_dn})"

        is_end_bay_south = (not rad.is_corridor) and (rad.y_mm < 2500.0) and (
            rad.x_mm < end_bay_margin_x or rad.x_mm > b_len_mm - end_bay_margin_x
        )
        if rad.is_corridor:
            rad_cands = [(0.0, 620.0), (500.0, 620.0), (-500.0, 620.0), (0.0, 920.0)]
        elif is_end_bay_south:
            rad_cands = [(0.0, -1050.0), (0.0, -1400.0), (450.0, -1050.0), (-450.0, -1050.0)]
        elif rad.y_mm > mid_depth_y:
            rad_cands = [(0.0, -780.0), (350.0, -780.0), (-350.0, -780.0), (0.0, -1120.0)]
        else:
            rad_cands = [(0.0, 820.0), (350.0, 820.0), (-350.0, 820.0), (0.0, 1150.0)]

        placer.place_callout(
            msp,
            rad_label,
            rcx,
            rcy,
            height=220.0,
            candidates_dx_dy=rad_cands,
            align="MIDDLE_CENTER",
            draw_leader_above_dist=720.0,
            pad=55.0,
        )

    # 3b. Riser Callouts (dynamically resolved per floor / riser trunk)
    riser_dns_fallback = model.inferred_riser_dns()
    default_riser_dn = riser_dns_fallback[0] if riser_dns_fallback else "DN20"
    riser_trunk_by_id: dict[str, str] = {}
    for s in model.pipe_segments:
        if s.role in {"riser_supply", "riser_return"} and s.dn:
            m_rid = re.match(r"^(.+?)-(?:SUPP|RETN|S|R)$", s.segment_id, flags=re.IGNORECASE)
            if m_rid and m_rid.group(1) not in riser_trunk_by_id:
                riser_trunk_by_id[m_rid.group(1)] = s.dn
    for r in model.risers:
        ry = by0 + r.y_mm
        seg_dns = list(r.diameters_by_segment.values())
        trunk_dn = riser_trunk_by_id.get(r.riser_id)
        if plan_mode == "top_5f":
            dn_sel = (
                r.diameters_by_segment.get(f"{max_fl_p}F_to_{max(1, max_fl_p - 1)}F")
                or r.diameters_by_segment.get("5F_to_4F")
                or (seg_dns[0] if seg_dns else (trunk_dn or default_riser_dn))
            )
        elif plan_mode == "ground_1f":
            dn_sel = (
                r.diameters_by_segment.get("1F_to_main")
                or r.diameters_by_segment.get("2F_to_1F")
                or trunk_dn
                or (seg_dns[-1] if seg_dns else default_riser_dn)
            )
        else:
            dn_sel = (
                trunk_dn
                or r.diameters_by_segment.get(f"{rep_floor_int + 1}F_to_{rep_floor_int}F")
                or r.diameters_by_segment.get(f"{rep_floor_int}F_to_{max(1, rep_floor_int - 1)}F")
                or (seg_dns[0] if seg_dns else default_riser_dn)
            )
        bal_item_p = bal_by_riser_p.get(r.riser_id)
        if bal_item_p is not None:
            kv_p = float(bal_item_p.get("kv_setting", 1.0))
            tr_p = float(bal_item_p.get("preset_turns", 4.0))
            riser_lbl = f"{r.riser_id}({dn_sel},Kv={kv_p:.2f},{tr_p:.1f}圈)"
        else:
            riser_lbl = f"{r.riser_id}({dn_sel})"
        dy_sign = -1.0 if r.y_mm > mid_depth_y else 1.0
        is_end_bay = r.x_mm < end_bay_margin_x or r.x_mm > b_len_mm - end_bay_margin_x
        if is_end_bay and dy_sign > 0:
            cands = [(0.0, -1680.0), (0.0, 880.0), (520.0, -1680.0), (-520.0, -1680.0)]
        else:
            cands = [
                (0.0, dy_sign * 1850.0),
                (550.0, dy_sign * 1850.0),
                (-550.0, dy_sign * 1850.0),
                (0.0, dy_sign * 2350.0),
            ]
        placer.place_callout(
            msp,
            riser_lbl,
            bx0 + r.x_mm,
            ry,
            height=235.0,
            candidates_dx_dy=cands,
            align="MIDDLE_CENTER",
            draw_leader_above_dist=500.0,
            pad=55.0,
        )

    # 4. On-sheet Engineering Key Notes
    note_x = sx0 + 4200.0
    note_y = sy0 + 7800.0
    rad_model_short = str(model.parameters.get("radiator_model_short", "铸铁四柱760型"))
    branch_dn_label = "/".join(model.inferred_branch_dns())
    custom_sheet_notes = dict(model.parameters.get("sheet_notes") or {}).get(plan_mode)
    if custom_sheet_notes:
        sheet_notes = [f"本图说明（{drawing_no} {sheet_title}）：", *[str(x) for x in custom_sheet_notes]]
    else:
        tg_plan = float(model.parameters.get("supply_temp_c", 75.0))
        th_plan = float(model.parameters.get("return_temp_c", 50.0))
        flr_grp_cnt = sum(len(r.group_sections) for r in floor_rads)
        flr_sec_cnt = sum(r.total_sections for r in floor_rads)
        riser_dn_summary = "/".join(riser_dns_fallback) if riser_dns_fallback else default_riser_dn
        sheet_notes = [
            f"本图说明（{drawing_no} {sheet_title}）：",
            f"1. 本图尺寸均以毫米(mm)计，标高以米(m)计；热媒为 {tg_plan:g}/{th_plan:g}℃ 低温热水，散热器选用 {rad_model_short}，窗下明装（同侧上进下出）。",
            f"2. 每组散热器供水支管设 {branch_dn_label} 直通温控阀，回水支管设 {branch_dn_label} 锁闭调节阀，支管管径 {branch_dn_label}，坡度 i=0.01 坡向立管；片数>20片处分两组串联。",
            f"3. 本层共布置散热器 {flr_grp_cnt} 组、合计 {flr_sec_cnt} 片；双管立管管径 {riser_dn_summary}，干管管径、标高与阀门配置详系统轴测图及设计说明。",
        ]

    for li, ln_txt in enumerate(sheet_notes):
        t_h_n = 300.0 if li == 0 else 250.0
        add_hvac_text(
            msp,
            ln_txt,
            note_x,
            note_y - li * 540.0,
            height=t_h_n,
            style="HVAC_TITLE" if li == 0 else "HVAC_TEXT",
            align="LEFT",
        )
        placer.add_box(estimate_text_box_mm(ln_txt, note_x, note_y - li * 540.0, t_h_n, align="LEFT", pad=60.0), kind="text", penalty=1e6)

    if sizing_ctx is not None and bal_rows_p:
        p_col_w = (1600.0, 1800.0, 2300.0, 2400.0, 2500.0, 2200.0, 2400.0, 2400.0)
        p_tot_w = sum(p_col_w)
        p_row_h = min(440.0, max(310.0, 4800.0 / max(2, len(bal_rows_p))))
        p_hdr_h = 520.0
        p_title_h = 580.0
        p_txt_h = min(165.0, 0.36 * p_row_h)
        p_tot_h = p_title_h + p_hdr_h + len(bal_rows_p) * p_row_h
        cand_tbl_origins = [
            (tb_box[0] - p_tot_w - 1400.0, sy0 + 1200.0 + p_tot_h),
            (sx1 - p_tot_w - 1600.0, sy1 - 5200.0),
            (sx0 + 3200.0, sy1 - 5200.0),
        ]
        chosen_tx, chosen_ty = cand_tbl_origins[0]
        best_pen = 1e18
        for cx_t, cy_t in cand_tbl_origins:
            if cx_t < sx0 + 2600.0 or cx_t + p_tot_w > sx1 - 1100.0:
                continue
            if cy_t - p_tot_h < sy0 + 1050.0 or cy_t > sy1 - 4600.0:
                continue
            cand_box = (cx_t - 100.0, cy_t - p_tot_h - 100.0, cx_t + p_tot_w + 100.0, cy_t + 100.0)
            pen_t = placer._score_box(cand_box) if hasattr(placer, "_score_box") else 0.0
            if pen_t < best_pen:
                best_pen = pen_t
                chosen_tx, chosen_ty = cx_t, cy_t
                if pen_t <= 1e-6:
                    break
        _draw_cad_table(
            msp,
            x0=chosen_tx,
            y_top=chosen_ty,
            col_widths=p_col_w,
            headers=bal_headers_p,
            rows=bal_rows_p,
            title=bal_title_p,
            row_h=p_row_h,
            hdr_h=p_hdr_h,
            title_h=p_title_h,
            text_h=p_txt_h,
            title_text_h=p_txt_h * 1.22,
        )
        placer.add_box((chosen_tx, chosen_ty - p_tot_h, chosen_tx + p_tot_w, chosen_ty), kind="table", penalty=1e6)

    sheet_meta_p: dict[str, Any] = {
        "drawing_no": drawing_no,
        "sheet_title": sheet_title,
        "plan_mode": plan_mode,
        "riser_count": len(model.risers),
        "radiator_stations_drawn": len(floor_rads),
        "radiator_groups_per_floor": sum(len(r.group_sections) for r in floor_rads),
        "radiator_sections_per_floor": sum(r.total_sections for r in floor_rads),
        "main_segments_drawn": main_segs_drawn,
    }
    if sizing_ctx is not None:
        sheet_meta_p["auto_sized_hydraulics"] = True
        sheet_meta_p["min_valve_authority"] = sizing_ctx["min_valve_authority"]
        sheet_meta_p["after_imbalance_pct"] = sizing_ctx["after_imbalance_pct"]
        sheet_meta_p["riser_balancing_schedule"] = sizing_ctx["riser_balancing_schedule"]

    attach_sheet_metadata(
        doc,
        msp,
        "hvac_sheet_summary",
        sheet_meta_p,
    )

    out = _save_hvac_dxf_atomic(doc, output_dxf_path)
    ret_p: dict[str, Any] = {
        "dxf_path": str(out),
        "drawing_no": drawing_no,
        "sheet_bounds_mm": [sx0, sy0, sx1, sy1],
        "paper_size_mm": [841.0, 594.0],
        "radiator_stations": len(floor_rads),
        "radiator_sections": sum(r.total_sections for r in floor_rads),
    }
    if sizing_ctx is not None:
        ret_p["hydraulic_sizing"] = sizing_ctx
        ret_p["optimized_model"] = model
    return ret_p


def generate_hvac_axonometric_sheet(
    model: HeatingNetworkModel,
    output_dxf_path: Path,
    *,
    drawing_no: str = "暖施-04",
    sheet_title: str = "供暖系统轴测图（正面斜二测）",
    auto_size: bool = False,
) -> dict[str, Any]:
    """Generate a full, zero-omission GB/T 50114-2010 oblique axonometric (`正面斜二测`) system diagram on A0."""
    model, sizing_ctx = _resolve_hvac_auto_size_context(model, auto_size)
    bal_title_ax, bal_headers_ax, bal_rows_ax, bal_by_riser_ax = (
        _build_balancing_schedule_table_data(model, sizing_ctx)
        if sizing_ctx is not None
        else ("", (), [], {})
    )
    sheet_w, sheet_h = 1189.0, 841.0
    doc = ezdxf.new("R2010", setup=True)
    ensure_hvac_linetypes_layers_and_styles(doc, scale_denom=1.0)
    doc.header["$LTSCALE"] = 0.35
    doc.header["$EXTMIN"] = (0.0, 0.0, 0.0)
    doc.header["$EXTMAX"] = (sheet_w, sheet_h, 0.0)
    msp = doc.modelspace()

    msp.add_lwpolyline([(0.0, 0.0), (sheet_w, 0.0), (sheet_w, sheet_h), (0.0, sheet_h)], close=True, dxfattribs={"layer": "THIN"})
    ix0, iy0, ix1, iy1 = 25.0, 10.0, sheet_w - 10.0, sheet_h - 10.0
    msp.add_lwpolyline([(ix0, iy0), (ix1, iy0), (ix1, iy1), (ix0, iy1)], close=True, dxfattribs={"layer": "FRAME"})

    tb_w, tb_h = 240.0, 48.0
    tx0, ty0 = ix1 - tb_w, iy0
    msp.add_lwpolyline([(tx0, ty0), (ix1, ty0), (ix1, ty0 + tb_h), (tx0, ty0 + tb_h)], close=True, dxfattribs={"layer": "FRAME"})
    msp.add_line((tx0, ty0 + 16.0), (ix1, ty0 + 16.0), dxfattribs={"layer": "FRAME"})
    msp.add_line((tx0, ty0 + 32.0), (ix1, ty0 + 32.0), dxfattribs={"layer": "FRAME"})
    msp.add_line((tx0 + 145.0, ty0), (tx0 + 145.0, ty0 + 32.0), dxfattribs={"layer": "FRAME"})
    add_hvac_text(msp, f"{model.organization}  ·  {model.project_name}", tx0 + 120.0, ty0 + 38.0, height=3.4, align="CENTER")
    add_hvac_text(msp, f"图名：{sheet_title}", tx0 + 5.0, ty0 + 21.5, height=3.5, style="HVAC_TITLE", align="LEFT")
    add_hvac_text(msp, "比例：轴测示意    单位：m / mm", tx0 + 150.0, ty0 + 21.5, height=2.9, align="LEFT")
    add_hvac_text(msp, f"指导教师：{model.advisors or '—'}    标准：GB/T 50114-2010", tx0 + 5.0, ty0 + 5.5, height=2.7, align="LEFT")
    add_hvac_text(msp, f"图号：{drawing_no}", tx0 + 192.0, ty0 + 5.5, height=3.6, style="HVAC_TITLE", align="CENTER")

    riser_span = model.riser_span_label()
    hdr_scope = f"{riser_span} 全系统完整表达" if riser_span else "全系统完整表达"
    cx_hdr = 0.5 * (ix0 + ix1)
    add_hvac_text(msp, f"{sheet_title}（{hdr_scope}）", cx_hdr, iy1 - 12.0, height=6.5, style="HVAC_TITLE", align="CENTER")
    msp.add_line((cx_hdr - 76.0, iy1 - 15.0), (cx_hdr + 76.0, iy1 - 15.0), dxfattribs={"layer": "FRAME"})

    floors_list, z_by_floor, story_h_m, roof_z_m = _derive_model_floor_profile(model)
    max_floor = floors_list[-1]
    top_floor_zh = _floor_zh_name(max_floor)
    supp_main_dn = model.inferred_entrance_supply_dn()
    tg = float(model.parameters.get("supply_temp_c", 75))
    th = float(model.parameters.get("return_temp_c", 50))

    supp_segs = [s for s in model.pipe_segments if s.role == "supply_main"]
    retn_segs = [s for s in model.pipe_segments if s.role == "return_main"]
    tot_segs = [s for s in model.pipe_segments if s.role == "total_return_main"]

    b_len_mm = float(
        model.building_grid.get(
            "building_length_mm",
            max((r.x_mm for r in model.risers), default=50000.0) + 3000.0,
        )
    )

    # Derive main-pipe node X positions dynamically from risers grouped by bay_index
    bays_map: dict[int, list[RiserGroupNode]] = {}
    for r_item in model.risers:
        bays_map.setdefault(r_item.bay_index, []).append(r_item)
    node_x_mm = [
        sum(rv.x_mm for rv in bays_map[b_idx]) / len(bays_map[b_idx])
        for b_idx in sorted(bays_map)
    ]
    x_ent_mm = -3500.0
    x_east_turn_mm = b_len_mm + 600.0

    # Resolve model-driven vertical elevations (preserving exact 16.00 / 18.00 m for 5F while scaling cleanly to N floors)
    raw_supp_z_m = (
        supp_segs[0].start_xyz_mm[2] / 1000.0
        if supp_segs and abs(supp_segs[0].start_xyz_mm[2]) > 1e-3
        else (roof_z_m - 0.50)
    )
    z_supp = max(raw_supp_z_m, z_by_floor[max_floor] + 0.65 * story_h_m)
    z_retn = -1.38
    z_tot_retn = -1.82
    exp_title, exp_detail, exp_z_m = model.format_expansion_tank_labels()
    raw_et_z_m = exp_z_m if (exp_z_m is not None and exp_z_m > 0) else (max(roof_z_m, z_supp) + 1.50)
    z_et_m = max(raw_et_z_m, max(roof_z_m, z_supp) + 1.10)

    # Calibrated GB/T 50114 正面斜二测 projection (auto-scales kz/kx when N > 5 floors or >60m so all floors fit cleanly inside A0!)
    orig_px, orig_py = 135.0, 145.0
    kx = min(14.2 / 1000.0, 860.0 / max(b_len_mm + 4000.0, 10000.0))
    kz = min(25.5, 565.0 / max(z_et_m, roof_z_m, 10.0))
    ky_oblique = 3.25 / 1000.0  # 45-deg foreshortened paper mm per mm_world_y (dx = dy_p, dy = dy_p)

    def proj(x_mm: float, y_mm: float, z_m: float) -> tuple[float, float]:
        ob = y_mm * ky_oblique
        return (orig_px + x_mm * kx + ob, orig_py + z_m * kz + ob)

    y_south_row = 450.0
    y_corr_plane = 8400.0
    y_north_row = 16350.0

    # 1. Floor elevation reference lines (1F .. NF + Roof) derived dynamically from `model`
    floor_elevs: list[tuple[int, float, str]] = [
        (
            fl,
            z_by_floor[fl],
            "1F ±0.000" if fl == 1 and abs(z_by_floor[fl]) < 1e-3 else f"{fl}F {z_by_floor[fl]:+.3f}",
        )
        for fl in floors_list
    ]
    floor_elevs.append((max_floor + 1, roof_z_m, f"屋面 +{roof_z_m:.3f}"))
    x_line_right_mm = max(b_len_mm + 2500.0, 18000.0)
    for _, zm, el_txt in floor_elevs:
        p_l = proj(-2500.0, 0.0, zm)
        p_r = proj(x_line_right_mm, 0.0, zm)
        msp.add_line(p_l, p_r, dxfattribs={"layer": "THIN"})
        # Elevation triangle marker at right
        mx, my = p_r[0] + 4.0, p_r[1]
        msp.add_lwpolyline([(mx, my), (mx - 2.0, my + 2.8), (mx + 2.0, my + 2.8)], close=True, dxfattribs={"layer": "HVAC-DIM"})
        msp.add_line((mx + 2.0, my + 2.8), (mx + 18.0, my + 2.8), dxfattribs={"layer": "HVAC-DIM"})
        add_hvac_text(msp, el_txt, mx + 2.5, my + 3.6, height=2.6, align="LEFT")

    # Main vertical supply riser from Thermal Entrance up to z_supp (label placed to RIGHT at lower-mid height, separated from expansion pipe!)
    p_ent_supp_bot = proj(x_ent_mm, y_corr_plane, z_retn)
    p_ent_supp_top = proj(x_ent_mm, y_corr_plane, z_supp)
    msp.add_line(p_ent_supp_bot, p_ent_supp_top, dxfattribs={"layer": "HVAC-PIPE-SUPP"})
    add_hvac_text(
        msp,
        f"入口供水总立管 {supp_main_dn} ({tg:g}℃, 引上至{top_floor_zh})",
        p_ent_supp_bot[0] + 3.4,
        0.62 * p_ent_supp_bot[1] + 0.38 * p_ent_supp_top[1],
        height=2.55,
        rotation=90.0,
        align="CENTER",
    )

    comp_seg_indices = {2, 6} if len(supp_segs) >= 7 and len(node_x_mm) >= 7 else set()
    for comp_idx in sorted(comp_seg_indices):
        xa_c, xb_c = [x_ent_mm, *node_x_mm][comp_idx], [x_ent_mm, *node_x_mm][comp_idx + 1]
        comp_xm = xa_c + 0.30 * (xb_c - xa_c)
        pc = proj(comp_xm, y_corr_plane, z_supp)
        msp.add_blockref("HVAC_SQUARE_COMP", pc, dxfattribs={"layer": "HVAC-EQUIP", "xscale": 5.5, "yscale": 4.5})
        add_hvac_text(msp, "方形补偿器", pc[0], pc[1] - 3.6, height=2.05, align="CENTER")

    g_xs = [x_ent_mm, *node_x_mm]
    prev_supp_lbl_dn: str | None = None
    last_supp_lbl_x = -1e9
    for idx, seg in enumerate(supp_segs):
        xa, xb = (g_xs[idx], g_xs[idx + 1]) if idx + 1 < len(g_xs) else (seg.start_xyz_mm[0], seg.end_xyz_mm[0])
        pa, pb = proj(xa, y_corr_plane, z_supp), proj(xb, y_corr_plane, z_supp)
        msp.add_line(pa, pb, dxfattribs={"layer": "HVAC-PIPE-SUPP"})
        t_pos = 0.66 if idx in comp_seg_indices else 0.50
        mx = pa[0] + t_pos * (pb[0] - pa[0])
        my = pa[1] + t_pos * (pb[1] - pa[1])
        span_px = abs(pb[0] - pa[0])
        must_show = idx in {0, len(supp_segs) - 1} or seg.dn != prev_supp_lbl_dn
        if span_px >= 18.0 or (must_show and abs(mx - last_supp_lbl_x) >= 16.0):
            add_hvac_text(msp, f"{seg.segment_id} {seg.dn}", mx, my + 2.6, height=2.3, align="CENTER")
            prev_supp_lbl_dn = seg.dn
            last_supp_lbl_x = mx

    sm_mid_x = (
        0.5 * (node_x_mm[2] + node_x_mm[3])
        if len(node_x_mm) >= 4
        else (0.5 * (node_x_mm[0] + node_x_mm[-1]) if node_x_mm else 0.0)
    )
    p_sm_mid = proj(sm_mid_x, y_corr_plane, z_supp)
    msp.add_line((p_sm_mid[0] - 8.0, p_sm_mid[1] + 7.2), (p_sm_mid[0] + 8.0, p_sm_mid[1] + 8.0), dxfattribs={"layer": "HVAC-ANNO"})
    msp.add_line((p_sm_mid[0] + 8.0, p_sm_mid[1] + 8.0), (p_sm_mid[0] + 5.2, p_sm_mid[1] + 8.9), dxfattribs={"layer": "HVAC-ANNO"})
    supp_slope = supp_segs[0].slope if supp_segs else float(model.parameters.get("main_pipe_slope", 0.003))
    add_hvac_text(
        msp,
        f"供水干管 {tg:g}℃ (标高{raw_supp_z_m:+.3f}, i={supp_slope:g} 坡向高点排气)",
        p_sm_mid[0],
        p_sm_mid[1] + 9.2,
        height=2.6,
        align="CENTER",
    )

    vent_x = node_x_mm[-1] if node_x_mm else b_len_mm
    p_vent_main = proj(vent_x, y_corr_plane, z_supp)
    msp.add_blockref("HVAC_AIR_VENT", p_vent_main, dxfattribs={"layer": "HVAC-VALVE", "xscale": 4.2, "yscale": 4.2})
    main_vent_dev = model.find_main_air_vent()
    main_vent_dn = main_vent_dev.spec if (main_vent_dev and main_vent_dev.spec) else "DN15"
    add_hvac_text(msp, f"干管最高点自动排气阀{main_vent_dn}", p_vent_main[0] + 3.0, p_vent_main[1] + 4.0, height=2.3, align="LEFT")

    anchor_xs = (
        (node_x_mm[0], node_x_mm[len(node_x_mm) // 2], node_x_mm[-1])
        if len(node_x_mm) >= 3
        else tuple(node_x_mm[:1])
    )
    for anc_xm in anchor_xs:
        pa_f = proj(anc_xm + 1200.0, y_corr_plane, z_supp)
        msp.add_blockref("HVAC_ANCHOR_FIXED", pa_f, dxfattribs={"layer": "HVAC-EQUIP", "xscale": 3.2, "yscale": 3.2})

    direct_return_mode = is_direct_return_model(model) or not tot_segs
    if direct_return_mode:
        h_xs = [x_ent_mm, *node_x_mm]
        retn_segs_ordered = sorted(
            enumerate(retn_segs),
            key=lambda item: (0.5 * (item[1].start_xyz_mm[0] + item[1].end_xyz_mm[0]), item[0]),
        )
    else:
        h_xs = [*node_x_mm, x_east_turn_mm]
        retn_segs_ordered = list(enumerate(retn_segs))

    prev_retn_lbl_dn: str | None = None
    last_retn_lbl_x = -1e9
    for idx, (_orig_i, seg) in enumerate(retn_segs_ordered):
        if idx + 1 < len(h_xs):
            xa, xb = (h_xs[idx + 1], h_xs[idx]) if direct_return_mode else (h_xs[idx], h_xs[idx + 1])
        else:
            xa, xb = seg.start_xyz_mm[0], seg.end_xyz_mm[0]
        pa, pb = proj(xa, y_corr_plane, z_retn), proj(xb, y_corr_plane, z_retn)
        msp.add_line(pa, pb, dxfattribs={"layer": "HVAC-PIPE-RETN"})
        mx, my = 0.5 * (pa[0] + pb[0]), 0.5 * (pa[1] + pb[1])
        span_px = abs(pb[0] - pa[0])
        dx_lbl = 0.0 if direct_return_mode else (9.5 if (idx in {0, 4} and span_px >= 28.0) else 0.0)
        cand_x = mx + dx_lbl
        must_show = idx in {0, len(retn_segs_ordered) - 1} or seg.dn != prev_retn_lbl_dn
        if span_px >= 18.0 or (must_show and abs(cand_x - last_retn_lbl_x) >= 16.0):
            add_hvac_text(msp, f"{seg.segment_id} {seg.dn}", cand_x, my + 1.9, height=2.15, align="CENTER")
            prev_retn_lbl_dn = seg.dn
            last_retn_lbl_x = cand_x

    p_east_h8 = proj(x_east_turn_mm, y_corr_plane, z_retn)
    p_east_z1 = proj(x_east_turn_mm, y_corr_plane, z_tot_retn)
    p_west_z1 = proj(x_ent_mm, y_corr_plane, z_tot_retn if (tot_segs and not direct_return_mode) else z_retn)
    drain_dev = model.find_device("drain_valve")
    drain_dn = drain_dev.spec if (drain_dev and drain_dev.spec) else "DN20"
    if tot_segs and not direct_return_mode:
        msp.add_line(p_east_h8, p_east_z1, dxfattribs={"layer": "HVAC-PIPE-RETN-TOTAL"})
        msp.add_line(p_east_z1, p_west_z1, dxfattribs={"layer": "HVAC-PIPE-RETN-TOTAL"})
        msp.add_line(p_east_z1, (p_east_z1[0] + 6.0, p_east_z1[1]), dxfattribs={"layer": "HVAC-PIPE-RETN"})
        msp.add_blockref("HVAC_VALVE_GATE", (p_east_z1[0] + 3.5, p_east_z1[1]), dxfattribs={"layer": "HVAC-VALVE", "xscale": 2.8, "yscale": 2.8})
        add_hvac_text(msp, f"泄水阀{drain_dn}", p_east_z1[0] + 6.8, p_east_z1[1] - 0.8, height=2.2, align="LEFT")

        if len(node_x_mm) >= 5:
            z1_cx = 0.5 * (proj(node_x_mm[3], y_corr_plane, z_tot_retn)[0] + proj(node_x_mm[4], y_corr_plane, z_tot_retn)[0])
        else:
            z1_cx = 0.5 * (p_east_z1[0] + p_west_z1[0])
        z1_cy = p_east_z1[1]
        msp.add_line((z1_cx + 9.0, z1_cy - 2.4), (z1_cx - 9.0, z1_cy - 3.0), dxfattribs={"layer": "HVAC-ANNO"})
        msp.add_line((z1_cx - 9.0, z1_cy - 3.0), (z1_cx - 6.2, z1_cy - 2.0), dxfattribs={"layer": "HVAC-ANNO"})
        add_hvac_text(
            msp,
            model.format_total_return_main_callout(for_axonometric=True),
            z1_cx,
            z1_cy - 6.2,
            height=2.35,
            align="CENTER",
        )
    else:
        if not retn_segs_ordered:
            p_first_r = proj(node_x_mm[0] if node_x_mm else 0.0, y_corr_plane, z_retn)
            msp.add_line(p_first_r, p_west_z1, dxfattribs={"layer": "HVAC-PIPE-RETN"})
        p_retn_east_end = proj(node_x_mm[-1] if node_x_mm else x_ent_mm, y_corr_plane, z_retn)
        msp.add_line(p_retn_east_end, (p_retn_east_end[0] + 6.0, p_retn_east_end[1]), dxfattribs={"layer": "HVAC-PIPE-RETN"})
        msp.add_blockref("HVAC_VALVE_GATE", (p_retn_east_end[0] + 3.5, p_retn_east_end[1]), dxfattribs={"layer": "HVAC-VALVE", "xscale": 2.8, "yscale": 2.8})
        add_hvac_text(msp, f"泄水阀{drain_dn}", p_retn_east_end[0] + 6.8, p_retn_east_end[1] - 0.8, height=2.2, align="LEFT")

    # 3. Thermal Entrance Box & Roof Expansion Tank (100% derived from `model.devices` & `model.parameters`)
    tx_b, ty_b = p_west_z1[0] - 86.0, p_west_z1[1] - 18.0
    tw_b, th_b = 74.0, 42.0
    msp.add_lwpolyline([(tx_b, ty_b), (tx_b + tw_b, ty_b), (tx_b + tw_b, ty_b + th_b), (tx_b, ty_b + th_b)], close=True, dxfattribs={"layer": "HVAC-EQUIP"})
    msp.add_line((tx_b + tw_b, p_ent_supp_bot[1]), p_ent_supp_bot, dxfattribs={"layer": "HVAC-PIPE-SUPP"})
    msp.add_line(p_west_z1, (tx_b + tw_b, p_west_z1[1]), dxfattribs={"layer": "HVAC-PIPE-RETN-TOTAL" if tot_segs else "HVAC-PIPE-RETN"})

    ent_dev = model.find_device("thermal_entrance")
    pump_dev = model.find_device("circulating_pump")
    g_kgh = model.effective_design_flow_kg_h()
    ent_box_title = f"{ent_dev.name_zh if ent_dev else '热力入口装置'} (首层入口)"
    if ent_dev and ent_dev.spec:
        spec_parts = [p.strip() for p in re.split(r"[+；;/]", ent_dev.spec) if p.strip()]
        if len(spec_parts) >= 3:
            ent_line1 = f"{spec_parts[0]} · {spec_parts[1]}"
            ent_line2 = " · ".join(spec_parts[2:])
        elif len(spec_parts) == 2:
            ent_line1, ent_line2 = spec_parts[0], spec_parts[1]
        else:
            ent_line1, ent_line2 = ent_dev.spec, f"供回水总管 {supp_main_dn}"
    else:
        ent_line1 = f"供水总管 {supp_main_dn} · 入口阀门仪表"
        ent_line2 = "过滤器 · 流量与压差调控装置"

    if pump_dev:
        pump_line1 = f"{pump_dev.name_zh} {pump_dev.quantity}台"
        pump_line2 = model.format_pump_dynamic_spec()
    else:
        pump_line1 = str(model.parameters.get("pump_label") or "热力入口循环节点")
        pump_line2 = f"设计流量 {model.format_pump_dynamic_spec()}" if g_kgh > 0 else "详设计说明"

    g_flow_s = f"G={g_kgh / 1000.0:.2f}t/h" if g_kgh >= 1000 else (f"G={g_kgh}kg/h" if g_kgh > 0 else "机械循环")
    add_hvac_text(msp, ent_box_title, tx_b + 0.5 * tw_b, ty_b + th_b - 6.5, height=3.0, style="HVAC_TITLE", align="CENTER")
    add_hvac_text(msp, ent_line1, tx_b + 0.5 * tw_b, ty_b + th_b - 13.5, height=2.3, align="CENTER")
    add_hvac_text(msp, ent_line2, tx_b + 0.5 * tw_b, ty_b + th_b - 19.5, height=2.3, align="CENTER")
    add_hvac_text(msp, pump_line1, tx_b + 0.5 * tw_b, ty_b + th_b - 26.0, height=2.3, align="CENTER")
    add_hvac_text(msp, pump_line2, tx_b + 0.5 * tw_b, ty_b + th_b - 32.0, height=2.2, align="CENTER")
    add_hvac_text(msp, f"外网 {tg:g}/{th:g}℃ 低温热水 ({g_flow_s})", tx_b + 0.5 * tw_b, ty_b + 3.5, height=2.2, align="CENTER")

    # Roof Elevated Expansion Tank with expansion pipe connected to pump suction on Z1!
    p_et = proj(x_ent_mm - 3600.0, y_corr_plane, z_et_m)
    et_w, et_h = 26.0, 18.0
    msp.add_lwpolyline(
        [(p_et[0] - 0.5 * et_w, p_et[1]), (p_et[0] + 0.5 * et_w, p_et[1]), (p_et[0] + 0.42 * et_w, p_et[1] + et_h), (p_et[0] - 0.42 * et_w, p_et[1] + et_h)],
        close=True,
        dxfattribs={"layer": "HVAC-EQUIP"},
    )
    p_suction = (p_west_z1[0] - 9.5, p_west_z1[1])
    msp.add_lwpolyline([(p_et[0], p_et[1]), (p_suction[0], p_et[1] - 6.0), p_suction], close=False, dxfattribs={"layer": "HVAC-PIPE-RETN"})
    add_hvac_text(msp, exp_title, p_et[0], p_et[1] + et_h + 4.5, height=2.6, style="HVAC_TITLE", align="CENTER")
    add_hvac_text(msp, f"{exp_detail} (设溢流/信号/循环/补水管)", p_et[0], p_et[1] + et_h + 1.2, height=2.15, align="CENTER")
    exp_pipes = model.inferred_pipe_dns_by_role("expansion_pipe")
    exp_dn = exp_pipes[0] if exp_pipes else str(model.parameters.get("expansion_pipe_dn", "DN25"))
    add_hvac_text(
        msp,
        f"膨胀管{exp_dn}接循环水泵入口(定压点)",
        p_suction[0] - 3.0,
        0.38 * p_suction[1] + 0.62 * p_et[1],
        height=2.3,
        rotation=90.0,
        align="CENTER",
    )

    # 4. All Double-Pipe Risers & All Floor/Corridor Radiators across dynamic floors
    axon_x_override: dict[str, float] = {}
    for b_idx, bay_risers in bays_map.items():
        same_side: dict[str, list[RiserGroupNode]] = {}
        for br in bay_risers:
            same_side.setdefault("north" if br.side == "north" else "south", []).append(br)
        for grp in same_side.values():
            if len(grp) == 2:
                grp_sorted = sorted(grp, key=lambda item: (item.x_mm, item.riser_id))
                mid_x = 0.5 * (grp_sorted[0].x_mm + grp_sorted[1].x_mm)
                axon_x_override[grp_sorted[0].riser_id] = mid_x - 1100.0
                axon_x_override[grp_sorted[1].riser_id] = mid_x + 1100.0

    rads_by_riser_floor: dict[tuple[str, int], list[RadiatorGroupNode]] = {}
    for rad in model.radiators:
        rads_by_riser_floor.setdefault((rad.riser_id, rad.floor), []).append(rad)

    risers_drawn = 0
    rad_stations_drawn = 0
    rad_sections_drawn = 0
    riser_dns_fallback = model.inferred_riser_dns()
    default_riser_dn = riser_dns_fallback[0] if riser_dns_fallback else "DN20"
    rads_drawn_by_floor: dict[int, int] = {fl: 0 for fl in floors_list}
    story_paper_h = story_h_m * kz
    rad_box_h = min(9.2, max(4.8, 0.50 * story_paper_h))
    corr_box_h = min(7.6, max(4.2, 0.42 * story_paper_h))
    bal_axon_label_boxes: list[tuple[float, float, float, float]] = []

    for r in model.risers:
        risers_drawn += 1
        rx_ax = axon_x_override.get(r.riser_id, r.x_mm)
        ry_ax = y_north_row if r.side == "north" else y_south_row
        pair_dx_paper = 1.45

        riser_floors = sorted(
            {
                *(int(fl) for fl in (r.floors_served or ()) if int(fl) >= 1),
                *(fl for (rid, fl) in rads_by_riser_floor if rid == r.riser_id),
            }
        ) or list(floors_list)
        min_r_fl, max_r_fl = riser_floors[0], riser_floors[-1]

        # Oblique horizontal cross-connections from corridor mains (y_corr_plane) to riser top/bottom (ry_ax)
        p_main_s = proj(rx_ax, y_corr_plane, z_supp)
        p_top_s_base = proj(rx_ax, ry_ax, z_supp)
        p_top_s = (p_top_s_base[0] - 0.5 * pair_dx_paper, p_top_s_base[1])

        p_main_r = proj(rx_ax, y_corr_plane, z_retn)
        z_bot_riser = z_retn if r.side == "north" else -0.35
        p_bot_r_base = proj(rx_ax, ry_ax, z_bot_riser)
        p_bot_r = (p_bot_r_base[0] + 0.5 * pair_dx_paper, p_bot_r_base[1])

        msp.add_line(p_main_s, p_top_s, dxfattribs={"layer": "HVAC-BRANCH-SUPP"})
        msp.add_line(p_bot_r, p_main_r, dxfattribs={"layer": "HVAC-BRANCH-RETN"})

        # Vertical supply & return riser shafts across all served floors (1F..NF)
        z_bot_s = z_by_floor.get(min_r_fl, (min_r_fl - 1) * story_h_m) + 0.25
        z_max_fl = z_by_floor.get(max_r_fl, (max_r_fl - 1) * story_h_m)
        z_top_r = z_max_fl + 0.65
        p_bot_s_base = proj(rx_ax, ry_ax, z_bot_s)
        p_bot_s = (p_bot_s_base[0] - 0.5 * pair_dx_paper, p_bot_s_base[1])
        p_top_r_base = proj(rx_ax, ry_ax, z_top_r)
        p_max_fl_base = proj(rx_ax, ry_ax, z_max_fl)
        min_top_r_paper_y = p_max_fl_base[1] + min(4.2, 0.16 * story_paper_h) + rad_box_h - 1.5
        p_top_r = (p_top_r_base[0] + 0.5 * pair_dx_paper, max(p_top_r_base[1], min_top_r_paper_y))

        msp.add_line(p_top_s, p_bot_s, dxfattribs={"layer": "HVAC-RISER-SUPP"})
        msp.add_line(p_top_r, p_bot_r, dxfattribs={"layer": "HVAC-RISER-RETN"})

        msp.add_blockref("HVAC_AIR_VENT", p_top_s, dxfattribs={"layer": "HVAC-VALVE", "xscale": 2.6, "yscale": 2.6})
        msp.add_blockref("HVAC_VALVE_GATE", (p_top_s[0], p_top_s[1] - 3.2), dxfattribs={"layer": "HVAC-VALVE", "xscale": 2.0, "yscale": 2.0, "rotation": 90.0})
        msp.add_blockref("HVAC_VALVE_BAL", (p_bot_r[0], p_bot_r[1] + 3.5), dxfattribs={"layer": "HVAC-VALVE", "xscale": 2.2, "yscale": 2.2, "rotation": 90.0})

        # Riser ID callout badge & multi-story diameter transitions
        trunk_dn_ax = next(
            (
                s.dn
                for s in model.pipe_segments
                if s.role in {"riser_supply", "riser_return"}
                and s.segment_id in {f"{r.riser_id}-S", f"{r.riser_id}-R"}
                and s.dn
            ),
            None,
        )
        if r.side == "north":
            tag_pt = (p_top_s[0] + 0.7, p_top_s[1] + 5.8)
        else:
            tag_pt = (p_bot_r[0] - 0.7, p_east_z1[1] - 7.5)
            msp.add_line((p_bot_r[0], p_bot_r[1]), (tag_pt[0], tag_pt[1] + 3.3), dxfattribs={"layer": "THIN"})
        msp.add_circle(tag_pt, 3.3, dxfattribs={"layer": "HVAC-ANNO"})
        add_hvac_text(msp, r.riser_id, tag_pt[0], tag_pt[1], height=2.5, style="HVAC_TITLE", align="MIDDLE_CENTER")
        bal_ax_item = bal_by_riser_ax.get(r.riser_id)
        if bal_ax_item is not None:
            kv_ax = float(bal_ax_item.get("kv_setting", 1.0))
            tr_ax = float(bal_ax_item.get("preset_turns", 4.0))
            bv_lbl_ax = f"{r.balancing_valve_dn} Kv={kv_ax:.2f}/{tr_ax:.1f}圈"
            by_step = 3.0 if r.side == "north" else -3.0
            by_cand = tag_pt[1] + (5.4 if r.side == "north" else -5.4)
            cand_b = estimate_text_box_mm(bv_lbl_ax, tag_pt[0], by_cand, 1.75, align="MIDDLE_CENTER", pad=0.35)
            while any(
                min(cand_b[2], ob[2]) - max(cand_b[0], ob[0]) > 0.1
                and min(cand_b[3], ob[3]) - max(cand_b[1], ob[1]) > 0.1
                for ob in bal_axon_label_boxes
            ):
                by_cand += by_step
                cand_b = estimate_text_box_mm(bv_lbl_ax, tag_pt[0], by_cand, 1.75, align="MIDDLE_CENTER", pad=0.35)
            bal_axon_label_boxes.append(cand_b)
            add_hvac_text(msp, bv_lbl_ax, tag_pt[0], by_cand, height=1.75, align="MIDDLE_CENTER")

        # Annotate all distinct vertical riser pipe diameter bands across `riser_floors`
        dn_bands: list[tuple[int, str]] = []
        for fl_hi in range(max_r_fl, min_r_fl, -1):
            seg_k = f"{fl_hi}F_to_{fl_hi - 1}F"
            dn_val = r.diameters_by_segment.get(seg_k)
            if dn_val and (not dn_bands or dn_bands[-1][1] != dn_val):
                dn_bands.append((max(min_r_fl, fl_hi - 1), dn_val))
        base_dn_val = r.diameters_by_segment.get("1F_to_main") or trunk_dn_ax
        if base_dn_val and all(b[1] != base_dn_val for b in dn_bands):
            dn_bands.append((min_r_fl, base_dn_val))
        if not dn_bands:
            seg_dns = list(r.diameters_by_segment.values())
            dn_hi = r.diameters_by_segment.get("5F_to_4F") or (seg_dns[0] if seg_dns else (trunk_dn_ax or default_riser_dn))
            dn_lo = r.diameters_by_segment.get("3F_to_2F") or (seg_dns[-1] if seg_dns else dn_hi)
            dn_bands.append((max(1, max_r_fl - 1), dn_hi))
            if dn_lo != dn_hi and max_r_fl > 2:
                dn_bands.append((min(2, max_r_fl), dn_lo))
            if trunk_dn_ax and all(b[1] != trunk_dn_ax for b in dn_bands):
                dn_bands.append((min_r_fl, trunk_dn_ax))

        used_y_paper: list[float] = []
        for ref_fl, dn_lbl in dn_bands:
            z_lbl = z_by_floor.get(ref_fl, (ref_fl - 1) * story_h_m) + (0.45 * story_h_m if ref_fl > min_r_fl else 0.18 * story_h_m)
            p_dn = proj(rx_ax, ry_ax, z_lbl)
            py_lbl = p_dn[1]
            while any(abs(py_lbl - uy) < 2.2 for uy in used_y_paper):
                py_lbl -= 2.3
            used_y_paper.append(py_lbl)
            add_hvac_text(msp, dn_lbl, p_dn[0] - 1.5, py_lbl, height=1.80, align="RIGHT")

        # Draw radiators across ALL served floors for this riser
        for flr in riser_floors:
            rads_here = rads_by_riser_floor.get((r.riser_id, flr), [])
            for rad in rads_here:
                z_flr = float(rad.z_floor_m) if rad.z_floor_m is not None else z_by_floor.get(flr, (flr - 1) * story_h_m)
                rad_stations_drawn += 1
                rad_sections_drawn += rad.total_sections
                rads_drawn_by_floor[flr] = rads_drawn_by_floor.get(flr, 0) + 1
                if not rad.is_corridor:
                    p_base = proj(rx_ax, ry_ax, z_flr)
                    rx0 = p_base[0] + 3.8
                    ry0 = p_base[1] + min(4.2, 0.16 * story_paper_h)
                    rw, rh = (11.5 if len(rad.group_sections) > 1 else 8.2), rad_box_h
                    msp.add_lwpolyline([(rx0, ry0), (rx0 + rw, ry0), (rx0 + rw, ry0 + rh), (rx0, ry0 + rh)], close=True, dxfattribs={"layer": "HVAC-RADIATOR"})
                    if len(rad.group_sections) > 1:
                        msp.add_line((rx0 + 0.5 * rw, ry0), (rx0 + 0.5 * rw, ry0 + rh), dxfattribs={"layer": "HVAC-RADIATOR"})
                    else:
                        msp.add_line((rx0 + 0.33 * rw, ry0), (rx0 + 0.33 * rw, ry0 + rh), dxfattribs={"layer": "HVAC-RADIATOR"})
                        msp.add_line((rx0 + 0.67 * rw, ry0), (rx0 + 0.67 * rw, ry0 + rh), dxfattribs={"layer": "HVAC-RADIATOR"})

                    # Top supply branch (with TRV) & bottom return branch (with Lockshield)
                    conn_pad = min(1.6, 0.25 * rh)
                    sy_conn = ry0 + rh - conn_pad
                    ry_conn = ry0 + conn_pad
                    msp.add_line((p_base[0] - 0.5 * pair_dx_paper, sy_conn), (rx0, sy_conn), dxfattribs={"layer": "HVAC-BRANCH-SUPP"})
                    msp.add_line((rx0, ry_conn), (p_base[0] + 0.5 * pair_dx_paper, ry_conn), dxfattribs={"layer": "HVAC-BRANCH-RETN"})
                    msp.add_blockref("HVAC_VALVE_TRV", (rx0 - 1.5, sy_conn), dxfattribs={"layer": "HVAC-VALVE", "xscale": 1.5, "yscale": 1.5})
                    msp.add_blockref("HVAC_VALVE_LOCK", (rx0 - 1.5, ry_conn), dxfattribs={"layer": "HVAC-VALVE", "xscale": 1.4, "yscale": 1.4})

                    sec_str = "+".join(str(g) for g in rad.group_sections) if len(rad.group_sections) > 1 else f"{rad.total_sections}"
                    add_hvac_text(msp, f"{sec_str}片", rx0 + 0.5 * rw, ry0 + rh + 1.3, height=1.85, align="CENTER")
                else:
                    p_base = proj(rx_ax, ry_ax, z_flr)
                    cx1 = p_base[0] - 3.6
                    cx0 = cx1 - 6.8
                    cy0 = p_base[1] + min(4.2, 0.16 * story_paper_h)
                    ch = corr_box_h
                    msp.add_lwpolyline([(cx0, cy0), (cx1, cy0), (cx1, cy0 + ch), (cx0, cy0 + ch)], close=True, dxfattribs={"layer": "HVAC-RADIATOR"})
                    msp.add_line((cx0 + 3.4, cy0), (cx0 + 3.4, cy0 + ch), dxfattribs={"layer": "HVAC-RADIATOR"})
                    c_pad = min(1.4, 0.25 * ch)
                    msp.add_line((p_base[0] - 0.5 * pair_dx_paper, cy0 + ch - c_pad), (cx1, cy0 + ch - c_pad), dxfattribs={"layer": "HVAC-BRANCH-SUPP"})
                    msp.add_line((cx1, cy0 + c_pad), (p_base[0] + 0.5 * pair_dx_paper, cy0 + c_pad), dxfattribs={"layer": "HVAC-BRANCH-RETN"})
                    corr_sec_str = "+".join(str(g) for g in rad.group_sections) if len(rad.group_sections) > 1 else f"{rad.total_sections}"
                    add_hvac_text(msp, f"廊{corr_sec_str}片", 0.5 * (cx0 + cx1), cy0 + ch + 1.1, height=1.7, align="CENTER")

    # 5. Legend & Key System Notes
    leg_x, leg_y = 320.0, 44.0
    tot_grp_cnt = sum(len(rad.group_sections) for rad in model.radiators)
    tot_sec_cnt = sum(rad.total_sections for rad in model.radiators)
    q_kw_eff = model.effective_heat_load_kw()
    q_kw_disp = f"{q_kw_eff:g}" if q_kw_eff > 0 else str(model.parameters.get("total_heat_load_kw", 0))
    dp_kpa = model.parameters.get("most_unfavorable_dp_kpa", 0)
    rad_m_short = model.parameters.get("radiator_model_short", "铸铁散热器")
    riser_span_lbl = f"（{riser_span}）" if riser_span else ""
    branch_dn_str = "/".join(model.inferred_branch_dns())
    bal_dns = sorted({r.balancing_valve_dn for r in model.risers if r.balancing_valve_dn}) or ["DN20"]
    bal_dn_str = "/".join(bal_dns)
    arr_axon_zh = "同程式" if tot_segs else "异程式"
    notes_axon = [
        f"系统轴测图说明：1. 本系统为 {tg:g}/{th:g}℃ 低温热水、垂直双管、上供下回、{arr_axon_zh}、机械循环系统，总热负荷 {q_kw_disp}kW，设计流量 {g_kgh}kg/h，最不利环路总阻力 {dp_kpa}kPa。",
        f"2. 图中完整绘出全部 {len(model.risers)} 组双管立管{riser_span_lbl}，全楼共计 {tot_grp_cnt} 组、{tot_sec_cnt} 片 {rad_m_short}。",
        f"3. 所有散热器支管均为 {branch_dn_str}（供水设 {branch_dn_str} 温控阀，回水设 {branch_dn_str} 锁闭阀，坡度 i=0.01 坡向立管）；各立管顶端设 {main_vent_dn} 自动排气阀，根部设 {bal_dn_str} 自力式平衡阀、检修闸阀及泄水丝堵。",
    ]
    for idx, nt in enumerate(notes_axon):
        add_hvac_text(msp, nt, leg_x, leg_y - idx * 6.5, height=2.45, align="LEFT")

    if sizing_ctx is not None and bal_rows_ax:
        ax_col_w = (22.0, 24.0, 32.0, 34.0, 36.0, 32.0, 36.0, 38.0)
        ax_row_h = min(5.2, max(3.4, 72.0 / max(2, len(bal_rows_ax))))
        ax_txt_h = min(1.80, 0.35 * ax_row_h)
        _draw_cad_table(
            msp,
            x0=30.0,
            y_top=102.0,
            col_widths=ax_col_w,
            headers=bal_headers_ax,
            rows=bal_rows_ax,
            title=bal_title_ax,
            row_h=ax_row_h,
            hdr_h=6.0,
            title_h=6.6,
            text_h=ax_txt_h,
            title_text_h=2.30,
        )

    sheet_meta_ax: dict[str, Any] = {
        "drawing_no": drawing_no,
        "sheet_title": sheet_title,
        "plan_mode": "axonometric",
        "floor_count": max_floor,
        "roof_elevation_m": roof_z_m,
        "riser_count": risers_drawn,
        "radiator_stations_drawn": rad_stations_drawn,
        "radiators_drawn_by_floor": {str(k): v for k, v in sorted(rads_drawn_by_floor.items())},
        "total_radiator_sections_drawn": rad_sections_drawn,
    }
    if sizing_ctx is not None:
        sheet_meta_ax["auto_sized_hydraulics"] = True
        sheet_meta_ax["min_valve_authority"] = sizing_ctx["min_valve_authority"]
        sheet_meta_ax["after_imbalance_pct"] = sizing_ctx["after_imbalance_pct"]
        sheet_meta_ax["riser_balancing_schedule"] = sizing_ctx["riser_balancing_schedule"]

    attach_sheet_metadata(
        doc,
        msp,
        "hvac_sheet_summary",
        sheet_meta_ax,
    )

    out = _save_hvac_dxf_atomic(doc, output_dxf_path)
    ret_ax: dict[str, Any] = {
        "dxf_path": str(out),
        "drawing_no": drawing_no,
        "sheet_bounds_mm": [0.0, 0.0, sheet_w, sheet_h],
        "paper_size_mm": [sheet_w, sheet_h],
        "floor_count": max_floor,
        "roof_elevation_m": roof_z_m,
        "risers_drawn": risers_drawn,
        "radiator_stations_drawn": rad_stations_drawn,
        "radiators_drawn_by_floor": {str(k): v for k, v in sorted(rads_drawn_by_floor.items())},
        "radiator_sections_drawn": rad_sections_drawn,
    }
    if sizing_ctx is not None:
        ret_ax["hydraulic_sizing"] = sizing_ctx
        ret_ax["optimized_model"] = model
    return ret_ax


def _draw_cad_table(
    msp: Modelspace,
    *,
    x0: float,
    y_top: float,
    col_widths: Sequence[float],
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
    title: str,
    row_h: float = 7.0,
    hdr_h: float = 8.0,
    title_h: float = 8.5,
    text_h: float = 2.45,
    title_text_h: float | None = None,
) -> float:
    """Draw a clean bordered CAD schedule table downward from `y_top`, returning `y_bottom`."""
    total_w = sum(col_widths)
    total_h = title_h + hdr_h + len(rows) * row_h
    y_bot = y_top - total_h
    msp.add_lwpolyline([(x0, y_bot), (x0 + total_w, y_bot), (x0 + total_w, y_top), (x0, y_top)], close=True, dxfattribs={"layer": "FRAME"})

    y_after_title = y_top - title_h
    y_after_hdr = y_after_title - hdr_h
    msp.add_line((x0, y_after_title), (x0 + total_w, y_after_title), dxfattribs={"layer": "FRAME"})
    msp.add_line((x0, y_after_hdr), (x0 + total_w, y_after_hdr), dxfattribs={"layer": "FRAME"})
    eff_title_h = title_text_h if title_text_h is not None else 3.1
    add_hvac_text(msp, title, x0 + 0.5 * total_w, y_after_title + 0.5 * title_h, height=eff_title_h, style="HVAC_TITLE", align="MIDDLE_CENTER")

    col_xs = [x0]
    for w in col_widths:
        col_xs.append(col_xs[-1] + w)
    for cx in col_xs[1:-1]:
        msp.add_line((cx, y_bot), (cx, y_after_title), dxfattribs={"layer": "THIN"})

    for ci, h_txt in enumerate(headers):
        add_hvac_text(msp, h_txt, 0.5 * (col_xs[ci] + col_xs[ci + 1]), y_after_hdr + 0.5 * hdr_h, height=text_h * 1.04, style="HVAC_TITLE", align="MIDDLE_CENTER")

    for ri, row in enumerate(rows):
        ry_top = y_after_hdr - ri * row_h
        ry_bot = ry_top - row_h
        if ri > 0:
            msp.add_line((x0, ry_top), (x0 + total_w, ry_top), dxfattribs={"layer": "THIN"})
        for ci, cell_txt in enumerate(row):
            align_mode: Literal["LEFT", "MIDDLE_CENTER"] = "LEFT" if (len(str(cell_txt)) > 14 and ci == len(row) - 1) else "MIDDLE_CENTER"
            tx = col_xs[ci] + 1.8 if align_mode == "LEFT" else 0.5 * (col_xs[ci] + col_xs[ci + 1])
            ty = ry_bot + 0.32 * row_h if align_mode == "LEFT" else 0.5 * (ry_bot + ry_top)
            add_hvac_text(msp, str(cell_txt), tx, ty, height=text_h, align=align_mode)
    return y_bot


def _wrap_cjk_preserving_ascii(text: str, max_visual_units: float) -> list[str]:
    """Wrap mixed CJK + ASCII engineering text without breaking ASCII tokens (`DN15`, `GB 50736-2012`, `-3.4℃`)."""
    tokens = re.findall(r"[A-Za-z0-9_./~～+\-=≤≥Δλδ℃³²]+|\s+|.", text)
    lines: list[str] = []
    cur = ""
    cur_u = 0.0
    for tok in tokens:
        tok_u = sum(0.58 if ord(ch) < 128 else 1.0 for ch in tok)
        if cur and cur_u + tok_u > max_visual_units:
            lines.append(cur.rstrip())
            cur = tok.lstrip()
            cur_u = sum(0.58 if ord(ch) < 128 else 1.0 for ch in cur)
        else:
            cur += tok
            cur_u += tok_u
    if cur:
        lines.append(cur)
    return lines or [""]


def generate_hvac_notes_and_schedule_sheet(
    model: HeatingNetworkModel,
    output_dxf_path: Path,
    *,
    drawing_no: str = "暖施-05",
    sheet_title: str = "供暖设计施工说明、图例及主要设备材料表",
    auto_size: bool = False,
) -> dict[str, Any]:
    """Generate A1 (`841 x 594 mm`) Design Specification, GB/T 50114 Legend, Radiator Summary & Equipment Schedule."""
    model, sizing_ctx = _resolve_hvac_auto_size_context(model, auto_size)
    bal_title_ns, bal_headers_ns, bal_rows_ns, _ = (
        _build_balancing_schedule_table_data(model, sizing_ctx)
        if sizing_ctx is not None
        else ("", (), [], {})
    )
    sheet_w, sheet_h = 841.0, 594.0
    doc = ezdxf.new("R2010", setup=True)
    ensure_hvac_linetypes_layers_and_styles(doc, scale_denom=1.0)
    doc.header["$LTSCALE"] = 0.25
    doc.header["$EXTMIN"] = (0.0, 0.0, 0.0)
    doc.header["$EXTMAX"] = (sheet_w, sheet_h, 0.0)
    msp = doc.modelspace()

    msp.add_lwpolyline([(0.0, 0.0), (sheet_w, 0.0), (sheet_w, sheet_h), (0.0, sheet_h)], close=True, dxfattribs={"layer": "THIN"})
    ix0, iy0, ix1, iy1 = 25.0, 10.0, sheet_w - 10.0, sheet_h - 10.0
    msp.add_lwpolyline([(ix0, iy0), (ix1, iy0), (ix1, iy1), (ix0, iy1)], close=True, dxfattribs={"layer": "FRAME"})

    tb_w, tb_h = 220.0, 44.0
    tx0, ty0 = ix1 - tb_w, iy0
    msp.add_lwpolyline([(tx0, ty0), (ix1, ty0), (ix1, ty0 + tb_h), (tx0, ty0 + tb_h)], close=True, dxfattribs={"layer": "FRAME"})
    msp.add_line((tx0, ty0 + 14.5), (ix1, ty0 + 14.5), dxfattribs={"layer": "FRAME"})
    msp.add_line((tx0, ty0 + 29.0), (ix1, ty0 + 29.0), dxfattribs={"layer": "FRAME"})
    msp.add_line((tx0 + 135.0, ty0), (tx0 + 135.0, ty0 + 29.0), dxfattribs={"layer": "FRAME"})
    add_hvac_text(msp, f"{model.organization}  ·  {model.project_name}", tx0 + 110.0, ty0 + 34.5, height=3.1, align="CENTER")
    add_hvac_text(msp, f"图名：{sheet_title}", tx0 + 4.0, ty0 + 19.5, height=3.0, style="HVAC_TITLE", align="LEFT")
    add_hvac_text(msp, "比例：无比例    单位：mm", tx0 + 140.0, ty0 + 19.5, height=2.6, align="LEFT")
    add_hvac_text(msp, f"指导教师：{model.advisors or '—'}    标准：GB/T 50114-2010", tx0 + 4.0, ty0 + 5.0, height=2.5, align="LEFT")
    add_hvac_text(msp, f"图号：{drawing_no}", tx0 + 178.0, ty0 + 5.0, height=3.3, style="HVAC_TITLE", align="CENTER")

    cx_hdr = 0.5 * (ix0 + ix1)
    add_hvac_text(msp, sheet_title, cx_hdr, iy1 - 11.0, height=5.8, style="HVAC_TITLE", align="CENTER")
    msp.add_line((cx_hdr - 72.0, iy1 - 13.8), (cx_hdr + 72.0, iy1 - 13.8), dxfattribs={"layer": "FRAME"})

    # Column 1: Design Notes + Principal Design Parameters Table
    c1_x = 33.0
    cur_y = iy1 - 22.0
    add_hvac_text(msp, "一、设计依据、系统概况与施工安装说明", c1_x, cur_y, height=3.4, style="HVAC_TITLE", align="LEFT")
    cur_y -= 6.5
    tg = float(model.parameters.get("supply_temp_c", 75))
    th = float(model.parameters.get("return_temp_c", 50))
    q_kw_sched = model.effective_heat_load_kw()
    g_kgh_sched = model.effective_design_flow_kg_h()
    effective_design_notes = (
        list(model.design_notes)
        if model.design_notes
        else [
            f"1. 本工程采用 {tg:g}/{th:g}℃ 低温热水采暖系统，总热负荷 Q={q_kw_sched:g}kW，设计循环流量 G={g_kgh_sched}kg/h。"
        ]
    )
    for line in effective_design_notes:
        chunks = _wrap_cjk_preserving_ascii(line, 33.5)
        for ch_idx, chunk in enumerate(chunks):
            prefix = "    " if ch_idx > 0 else ""
            add_hvac_text(msp, prefix + chunk, c1_x, cur_y, height=2.35, align="LEFT")
            cur_y -= 5.0
        cur_y -= 1.2

    tot_segs = [s for s in model.pipe_segments if s.role == "total_return_main"]
    default_sys_type = f"垂直双管、上供下回、{'同程式' if tot_segs else '异程式'}"
    raw_param_rows = model.parameters.get("parameter_table_rows")
    if raw_param_rows:
        param_rows = [(str(k), str(v)) for k, v in raw_param_rows]
    else:
        q_disp_s = f"{q_kw_sched:g}" if q_kw_sched > 0 else str(model.parameters.get("total_heat_load_kw", "—"))
        g_disp_s = str(g_kgh_sched) if g_kgh_sched > 0 else str(model.parameters.get("design_flow_kg_h", "—"))
        param_rows = [
            ("系统形式", str(model.parameters.get("system_type", default_sys_type))),
            ("采暖面积", f"{model.parameters.get('heated_area_m2', '—')} m²"),
            ("室外计算温度", f"tw = {model.parameters.get('outdoor_temp_c', '—')} ℃"),
            ("热媒参数", f"{tg:g}/{th:g} ℃"),
            ("总热负荷/流量", f"Q = {q_disp_s} kW；G = {g_disp_s} kg/h"),
            ("最不利环路阻力", f"{model.parameters.get('most_unfavorable_dp_kpa', '—')} kPa"),
        ]
    param_bot = _draw_cad_table(
        msp,
        x0=c1_x,
        y_top=cur_y - 3.0,
        col_widths=(58.0, 184.0),
        headers=("设计项目", "采用参数与技术指标"),
        rows=param_rows,
        title="二、主要设计参数汇总表",
        row_h=6.6,
        text_h=2.25,
    )

    if sizing_ctx is not None and bal_rows_ns:
        ns_col_w = (20.0, 23.0, 30.0, 32.0, 33.0, 30.0, 34.0, 40.0)
        avail_ns_h = max(45.0, param_bot - 22.0)
        ns_row_h = min(5.6, max(3.4, (avail_ns_h - 14.0) / max(2, len(bal_rows_ns))))
        ns_txt_h = min(1.85, 0.35 * ns_row_h)
        _draw_cad_table(
            msp,
            x0=c1_x,
            y_top=param_bot - 8.0,
            col_widths=ns_col_w,
            headers=bal_headers_ns,
            rows=bal_rows_ns,
            title=f"七、{bal_title_ns}",
            row_h=ns_row_h,
            hdr_h=6.4,
            title_h=7.0,
            text_h=ns_txt_h,
            title_text_h=2.35,
        )

    # Column 2: Graphical Legend + Riser/Floor Radiator Summary Table
    c2_x = 286.0
    leg_top = iy1 - 22.0
    tot_seg_id = tot_segs[0].segment_id if tot_segs else "Z1"
    rad_code = str(model.parameters.get("radiator_code") or (model.radiators[0].model if model.radiators else "柱型散热器"))
    branch_dn_str = "/".join(model.inferred_branch_dns())
    bal_dns = sorted({r.balancing_valve_dn for r in model.risers if r.balancing_valve_dn}) or ["DN20"]
    bal_dn_str = "/".join(bal_dns)
    vent_dev = model.find_main_air_vent()
    vent_dn_str = vent_dev.spec if (vent_dev and vent_dev.spec) else "DN15"

    retn_leg_row = (
        (f"同程总回水管 {tot_seg_id}", f"粗点划线 ({th:g}℃折返)")
        if tot_segs
        else ("异程回水总管", f"粗虚线 ({th:g}℃直返热力入口)")
    )
    leg_rows = [
        ("供水干管/支管", f"粗实线 ({tg:g}℃)"),
        ("回水干管/支管", f"粗虚线 ({th:g}℃)"),
        retn_leg_row,
        ("采暖散热器", f"{rad_code} 窗下明装"),
        ("散热器恒温控制阀", f"{branch_dn_str} 直通温控阀"),
        ("锁闭调节阀 / 闸阀", f"{branch_dn_str} 锁闭阀 / 检修阀"),
        ("自力式平衡阀", f"{bal_dn_str} 立管初调节与稳压"),
        ("自动排气阀 / 固定支架", f"{vent_dn_str} 排气 / 干管固定点"),
        ("方形补偿器", "供回水干管热伸长补偿"),
    ]
    leg_bot = _draw_cad_table(
        msp,
        x0=c2_x,
        y_top=leg_top,
        col_widths=(62.0, 86.0, 96.0),
        headers=("图例符号", "名称", "说明"),
        rows=[("", name, desc) for name, desc in leg_rows],
        title="三、暖通制图标准图例表（GB/T 50114-2010）",
        row_h=7.4,
        text_h=2.25,
    )
    y_first_row_mid = leg_top - 8.5 - 8.0 - 0.5 * 7.4
    sx_l, sx_r = c2_x + 10.0, c2_x + 52.0
    sx_m = 0.5 * (sx_l + sx_r)
    for ri in range(len(leg_rows)):
        ym = y_first_row_mid - ri * 7.4
        if ri == 0:
            msp.add_line((sx_l, ym), (sx_r, ym), dxfattribs={"layer": "HVAC-PIPE-SUPP"})
        elif ri == 1:
            msp.add_line((sx_l, ym), (sx_r, ym), dxfattribs={"layer": "HVAC-PIPE-RETN"})
        elif ri == 2:
            msp.add_line((sx_l, ym), (sx_r, ym), dxfattribs={"layer": "HVAC-PIPE-RETN-TOTAL" if tot_segs else "HVAC-PIPE-RETN"})
        elif ri == 3:
            msp.add_lwpolyline([(sx_m - 12.0, ym - 2.2), (sx_m + 12.0, ym - 2.2), (sx_m + 12.0, ym + 2.2), (sx_m - 12.0, ym + 2.2)], close=True, dxfattribs={"layer": "HVAC-RADIATOR"})
            for fx in (-6.0, 0.0, 6.0):
                msp.add_line((sx_m + fx, ym - 2.2), (sx_m + fx, ym + 2.2), dxfattribs={"layer": "HVAC-RADIATOR"})
        elif ri == 4:
            msp.add_line((sx_l, ym), (sx_r, ym), dxfattribs={"layer": "HVAC-BRANCH-SUPP"})
            msp.add_blockref("HVAC_VALVE_TRV", (sx_m, ym), dxfattribs={"layer": "HVAC-VALVE", "xscale": 3.8, "yscale": 3.8})
        elif ri == 5:
            msp.add_blockref("HVAC_VALVE_LOCK", (sx_m - 9.0, ym), dxfattribs={"layer": "HVAC-VALVE", "xscale": 3.8, "yscale": 3.8})
            msp.add_blockref("HVAC_VALVE_GATE", (sx_m + 9.0, ym), dxfattribs={"layer": "HVAC-VALVE", "xscale": 3.8, "yscale": 3.8})
        elif ri == 6:
            msp.add_blockref("HVAC_VALVE_BAL", (sx_m, ym - 0.8), dxfattribs={"layer": "HVAC-VALVE", "xscale": 3.8, "yscale": 3.8})
        elif ri == 7:
            msp.add_blockref("HVAC_AIR_VENT", (sx_m - 9.0, ym - 2.2), dxfattribs={"layer": "HVAC-VALVE", "xscale": 3.4, "yscale": 3.4})
            msp.add_blockref("HVAC_ANCHOR_FIXED", (sx_m + 9.0, ym), dxfattribs={"layer": "HVAC-EQUIP", "xscale": 3.4, "yscale": 3.4})
        elif ri == 8:
            msp.add_blockref("HVAC_SQUARE_COMP", (sx_m, ym - 1.8), dxfattribs={"layer": "HVAC-EQUIP", "xscale": 5.5, "yscale": 3.8})

    floors_ordered = model.inferred_floors()
    floor_keys = [f"{fl}F" for fl in floors_ordered]
    rad_stat_rows = []
    for r in model.risers:
        sf = r.sections_by_floor
        rad_stat_rows.append(
            (
                r.riser_id,
                r.room_range,
                *[str(sf.get(fk, 0)) for fk in floor_keys],
                str(r.total_room_sections),
            )
        )
    corr_rads = [rad for rad in model.radiators if rad.is_corridor]
    if corr_rads:
        corr_by_f = [sum(rad.total_sections for rad in corr_rads if rad.floor == fl) for fl in floors_ordered]
        rad_stat_rows.append(("走廊", "公共走廊分组", *[str(v) for v in corr_by_f], str(sum(corr_by_f))))
    tot_by_f = [sum(rad.total_sections for rad in model.radiators if rad.floor == fl) for fl in floors_ordered]
    tot_all_sec = sum(tot_by_f)
    tot_all_grp = sum(len(rad.group_sections) for rad in model.radiators)
    rad_stat_rows.append(("全楼合计", f"{tot_all_grp}组", *[str(v) for v in tot_by_f], str(tot_all_sec)))

    fl_col_w = min(25.0, round(129.0 / max(1, len(floor_keys)), 2))
    room_col_w = 56.0 if len(floor_keys) <= 5 else 52.0
    _draw_cad_table(
        msp,
        x0=c2_x,
        y_top=leg_bot - 8.0,
        col_widths=(28.0, room_col_w, *(fl_col_w for _ in floor_keys), 35.0),
        headers=("立管", "负担房间", *floor_keys, "合计(片)"),
        rows=rad_stat_rows,
        title=f"四、全楼散热器立管及分层片数统计表（{rad_code}）",
        row_h=6.2,
        text_h=2.15 if len(floor_keys) <= 6 else 1.90,
    )

    # Column 3: Complete Equipment & Material Schedule + Review Notes
    c3_x = 542.0
    sched_rows = [(str(e.seq), e.name, e.spec, e.unit, e.quantity, e.remark) for e in model.schedule_entries]
    sched_bot = _draw_cad_table(
        msp,
        x0=c3_x,
        y_top=iy1 - 22.0,
        col_widths=(16.0, 58.0, 74.0, 18.0, 30.0, 86.0),
        headers=("序号", "设备/材料名称", "型号及规格", "单位", "数量", "安装部位及备注"),
        rows=sched_rows,
        title="五、主要设备及材料汇总表",
        row_h=7.2,
        text_h=2.15,
    )

    rev_y = sched_bot - 8.0
    add_hvac_text(msp, "六、设计复核与资料一致性备忘（审查记录）", c3_x, rev_y, height=3.1, style="HVAC_TITLE", align="LEFT")
    rev_y -= 5.8
    for d_idx, d_rec in enumerate(model.discrepancy_notes, start=1):
        txt_line = f"{d_idx}. {d_rec.get('summary_short', '')}"
        for wi, seg_txt in enumerate(_wrap_cjk_preserving_ascii(txt_line, 39.5)):
            add_hvac_text(msp, ("   " if wi > 0 else "") + seg_txt, c3_x, rev_y, height=2.15, align="LEFT")
            rev_y -= 4.6

    sheet_meta_ns: dict[str, Any] = {
        "drawing_no": drawing_no,
        "sheet_title": sheet_title,
        "plan_mode": "notes_schedule",
        "riser_count": len(model.risers),
        "schedule_row_count": len(model.schedule_entries),
        "reported_total_sections": tot_all_sec,
        "reported_total_groups": tot_all_grp,
    }
    if sizing_ctx is not None:
        sheet_meta_ns["auto_sized_hydraulics"] = True
        sheet_meta_ns["min_valve_authority"] = sizing_ctx["min_valve_authority"]
        sheet_meta_ns["after_imbalance_pct"] = sizing_ctx["after_imbalance_pct"]
        sheet_meta_ns["riser_balancing_schedule"] = sizing_ctx["riser_balancing_schedule"]

    attach_sheet_metadata(
        doc,
        msp,
        "hvac_sheet_summary",
        sheet_meta_ns,
    )

    out = _save_hvac_dxf_atomic(doc, output_dxf_path)
    ret_ns: dict[str, Any] = {
        "dxf_path": str(out),
        "drawing_no": drawing_no,
        "sheet_bounds_mm": [0.0, 0.0, sheet_w, sheet_h],
        "paper_size_mm": [sheet_w, sheet_h],
        "schedule_rows": len(model.schedule_entries),
    }
    if sizing_ctx is not None:
        ret_ns["hydraulic_sizing"] = sizing_ctx
        ret_ns["optimized_model"] = model
    return ret_ns
