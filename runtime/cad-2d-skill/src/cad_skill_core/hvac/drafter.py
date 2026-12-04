"""Generic GB/T 50114-2010 HVAC floor-plan, oblique axonometric, and schedule CAD sheet drafters.

All three sheet types (`plan`, `axonometric`, `notes_schedule`) consume a single validated
`HeatingNetworkModel` so riser IDs, radiator counts, pipe diameters, valves, and equipment
stay 100% consistent across the entire drawing set.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import copy
import json
import math
from pathlib import Path
import re
from typing import Any, Literal

import ezdxf
from ezdxf.addons import Importer
from ezdxf.document import Drawing
from ezdxf.enums import TextEntityAlignment
from ezdxf.layouts import Modelspace

from cad_skill_core.civil.symbols import META_XDATA_APPID, attach_sheet_metadata

from .models import HeatingNetworkModel, PipeSegmentEdge, RadiatorGroupNode, RiserGroupNode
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
    "COLUMN": "ARCH-COLUMN",
    "WINDOW": "ARCH-WINDOW",
    "CURTWALL": "ARCH-WINDOW",
    "LVTRY_WINDOW": "ARCH-WINDOW",
    "LVTRY": "ARCH-FIXTURE",
    "STAIR": "ARCH-STAIR",
    "RAIL": "ARCH-STAIR",
    "HANDRAIL": "ARCH-STAIR",
    "2D_GROUND": "ARCH-GROUND",
    "AXIS": "ARCH-AXIS",
    "AXIS_TEXT": "ARCH-AXIS",
    "PUB_DIM": "ARCH-DIM",
    "DIM_SYMB": "ARCH-DIM",
    "PUB_TEXT": "ARCH-TEXT",
    "TH_TEXT": "ARCH-TEXT",
    "PUB_TITLE": "FRAME",
    "图签": "FRAME",
}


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
        # Will be filtered after proxy decoding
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

    # Vertical X-axis grid lines & top/bottom bubbles
    for xv, lbl in zip(x_axes, x_labels):
        y_bot_end = y_min - ext_out
        y_top_end = y_max + ext_out
        msp.add_line((xv, y_bot_end), (xv, y_top_end), dxfattribs={"layer": "ARCH-AXIS"})
        for yc in (y_bot_end - bub_r, y_top_end + bub_r):
            msp.add_circle((xv, yc), bub_r, dxfattribs={"layer": "ARCH-AXIS"})
            add_hvac_text(msp, lbl, xv, yc, height=450.0, layer="ARCH-AXIS", align="MIDDLE_CENTER")
            placer.add_box((xv - bub_r, yc - bub_r, xv + bub_r, yc + bub_r), kind="axis", penalty=90.0)

    # Horizontal Y-axis grid lines & left/right bubbles
    for yv, lbl in zip(y_axes, y_labels):
        x_left_end = x_min - ext_out
        x_right_end = x_max + ext_out
        msp.add_line((x_left_end, yv), (x_right_end, yv), dxfattribs={"layer": "ARCH-AXIS"})
        for xc in (x_left_end - bub_r, x_right_end + bub_r):
            msp.add_circle((xc, yv), bub_r, dxfattribs={"layer": "ARCH-AXIS"})
            add_hvac_text(msp, lbl, xc, yv, height=450.0, layer="ARCH-AXIS", align="MIDDLE_CENTER")
            placer.add_box((xc - bub_r, yv - bub_r, xc + bub_r, yv + bub_r), kind="axis", penalty=90.0)

    # Top two-tier linear dimensions (bay spans + overall building length)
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

    # Left two-tier vertical dimensions (depth spans + overall width)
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

    # Top centered main title & bottom-center sheet title banner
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


def _build_clean_plan_doc_from_base(
    base_dxf_path: Path,
    *,
    sx0: float,
    sy0: float,
    sx1: float,
    sy1: float,
) -> Drawing:
    """Reconstruct Tianzheng proxies in memory and import only clean 2D floor entities into a pristine R2010 DXF."""
    src_doc = ezdxf.readfile(base_dxf_path)
    ensure_hvac_linetypes_layers_and_styles(src_doc, scale_denom=100.0)
    reconstruct_tianzheng_entities_in_doc(
        src_doc,
        remove_proxies=True,
        text_style="ARCH_STYLE",
        skip_window_and_header_texts=True,
    )

    # Strip any stray proxy/3D entities inside block definitions before clean import
    for blk in src_doc.blocks:
        if blk.name.startswith("*"):
            continue
        for bent in list(blk):
            if bent.dxftype() in {"ACAD_PROXY_ENTITY", "3DSOLID", "BODY", "REGION"}:
                blk.delete_entity(bent)

    src_msp = src_doc.modelspace()
    kept_entities: list[Any] = []
    for ent in list(src_msp):
        if ent.dxftype() in {"ACAD_PROXY_ENTITY", "3DSOLID", "BODY", "REGION"}:
            continue
        xy = _entity_approx_xy(ent)
        if xy is None or not (sx0 - 2000.0 <= xy[0] <= sx1 + 2000.0 and sy0 - 2000.0 <= xy[1] <= sy1 + 2000.0):
            continue
        orig_lyr = str(ent.dxf.layer)
        # Drop sparse raw AXIS stub lines because we emit full continuous axis lines & bubbles from exact coordinates
        if orig_lyr.upper() in {"AXIS", "PUB_DIM"}:
            continue
        if orig_lyr in _ORIG_TO_ARCH_LAYER:
            ent.dxf.layer = _ORIG_TO_ARCH_LAYER[orig_lyr]
        if ent.dxftype() in {"TEXT", "MTEXT"} and str(ent.dxf.layer).startswith("ARCH-"):
            ent.dxf.style = "ARCH_STYLE"
        kept_entities.append(ent)

    doc = ezdxf.new("R2010", setup=True)
    ensure_hvac_linetypes_layers_and_styles(doc, scale_denom=100.0)
    importer = Importer(src_doc, doc)
    importer.import_entities(kept_entities, doc.modelspace())
    importer.finalize()

    # Re-apply standard HVAC layer styling after Importer (in case Importer copied raw source layer colors)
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
    return _ZH_FLOOR_NAMES.get(int(fl), f"{int(fl)}层")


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

    if len(z_by_floor) >= 2:
        f_lo, f_hi = min(z_by_floor), max(z_by_floor)
        story_h = (z_by_floor[f_hi] - z_by_floor[f_lo]) / max(1, f_hi - f_lo)
    else:
        story_h = float(model.building_grid.get("story_height_mm", 3300.0) or 3300.0) / 1000.0
    if story_h <= 0.5:
        story_h = 3.3

    for fl in floors_list:
        z_by_floor.setdefault(fl, round((fl - 1) * story_h, 4))
    roof_z_m = round(z_by_floor[max_floor] + story_h, 3)
    return floors_list, z_by_floor, story_h, roof_z_m


def generate_hvac_floor_plan_sheet(
    model: HeatingNetworkModel,
    base_dxf_path: Path,
    output_dxf_path: Path,
    *,
    plan_mode: Literal["ground_1f", "standard_2_4f", "top_5f"],
    drawing_no: str,
    sheet_title: str,
) -> dict[str, Any]:
    """Generate a 1:100 HVAC heating floor plan preserving the original reconstructed DWG base map."""
    floors_list_p, _, _, roof_z_p = _derive_model_floor_profile(model)
    max_fl_p = floors_list_p[-1]
    avail_floors = dict(model.building_grid.get("floors") or {})
    if plan_mode == "ground_1f":
        floor_key = "1F" if "1F" in avail_floors else next(iter(avail_floors))
        rep_floor_int = 1
    elif plan_mode == "standard_2_4f":
        floor_key = "3F" if "3F" in avail_floors else ("2F" if "2F" in avail_floors else next(iter(avail_floors)))
        rep_floor_int = min(2, max_fl_p)
    else:
        top_cand_key = f"{max_fl_p}F"
        floor_key = top_cand_key if top_cand_key in avail_floors else ("5F" if "5F" in avail_floors else list(avail_floors)[-1])
        rep_floor_int = max_fl_p
    f_info = avail_floors[floor_key]
    sx0, sy0, sx1, sy1 = [float(v) for v in f_info["sheet_outer_bounds_mm"]]
    bx0, by0 = [float(v) for v in f_info["building_origin_mm"]]

    doc = _build_clean_plan_doc_from_base(base_dxf_path, sx0=sx0, sy0=sy0, sx1=sx1, sy1=sy1)
    msp = doc.modelspace()

    doc.header["$EXTMIN"] = (sx0, sy0, 0.0)
    doc.header["$EXTMAX"] = (sx1, sy1, 0.0)
    doc.header["$LIMMIN"] = (sx0, sy0)
    doc.header["$LIMMAX"] = (sx1, sy1)

    placer = SmartLabelPlacer()
    # Register existing architectural room texts, walls, and restroom fixtures as obstacles
    for ent in msp:
        dt = ent.dxftype()
        lyr = str(ent.dxf.layer)
        if dt == "TEXT" and lyr == "ARCH-TEXT":
            ins = ent.dxf.insert
            txt_s = str(ent.dxf.text)
            placer.add_box(estimate_text_box_mm(txt_s, float(ins.x), float(ins.y), float(ent.dxf.height), align="MIDDLE_CENTER", pad=80.0), kind="text", penalty=1e6)
        elif dt == "LINE" and lyr in {"ARCH-WALL", "ARCH-WINDOW"}:
            placer.add_segment(float(ent.dxf.start.x), float(ent.dxf.start.y), float(ent.dxf.end.x), float(ent.dxf.end.y), 110.0, kind="wall", penalty=18.0)
        elif dt == "INSERT" and lyr == "ARCH-FIXTURE":
            ix, iy = float(ent.dxf.insert.x), float(ent.dxf.insert.y)
            placer.add_box((ix - 550.0, iy - 550.0, ix + 550.0, iy + 550.0), kind="fixture", penalty=80.0)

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

    # Corridor Y lines (in world sheet mm)
    y_corr_south = y_axes[1] if len(y_axes) >= 2 else (y_axes[0] if y_axes else by0 + 6000.0)
    y_corr_north = y_axes[2] if len(y_axes) >= 3 else (y_axes[-1] if y_axes else y_corr_south + 2400.0)
    y_supp_main = y_corr_south + 1750.0
    y_retn_main = y_corr_south + 1250.0
    y_total_retn = y_corr_south + 650.0

    riser_by_id: dict[str, RiserGroupNode] = {r.riser_id: r for r in model.risers}
    supp_segs_all = [s for s in model.pipe_segments if s.role == "supply_main"]
    tot_segs_all = [s for s in model.pipe_segments if s.role == "total_return_main"]
    ent_riser_seg = next((s for s in model.pipe_segments if s.role == "entrance_supply_riser"), None)
    supp_main_dn = ent_riser_seg.dn if ent_riser_seg else (supp_segs_all[0].dn if supp_segs_all else "DN65")
    supp_slope_s = f"{supp_segs_all[0].slope:g}" if supp_segs_all else "0.003"
    z1_seg = next((s for s in model.pipe_segments if s.segment_id.upper() == "Z1"), None) or (tot_segs_all[0] if tot_segs_all else None)
    z1_id = z1_seg.segment_id if z1_seg else "Z1"
    z1_dn = z1_seg.dn if z1_seg else "DN65"
    z1_len_s = f"{z1_seg.nominal_length_m:g}" if z1_seg else "57.6"
    z1_slope_s = f"{z1_seg.slope:g}" if z1_seg else "0.003"
    z1_elev_m = (z1_seg.start_xyz_mm[2] / 1000.0) if z1_seg else -0.65

    # 1. Draw Horizontal Mains First (so labels avoid pipes!)
    main_segs_drawn = 0
    if plan_mode == "top_5f":
        supp_segs = supp_segs_all
        wx_start = bx0 + 450.0  # Matches 1F vertical supply main riser at (bx0 + 450, y_supp_main)
        for idx, seg in enumerate(supp_segs):
            wx0 = wx_start if idx == 0 else (bx0 + seg.start_xyz_mm[0])
            wx1 = bx0 + seg.end_xyz_mm[0]
            msp.add_line((wx0, y_supp_main), (wx1, y_supp_main), dxfattribs={"layer": "HVAC-PIPE-SUPP"})
            placer.add_segment(wx0, y_supp_main, wx1, y_supp_main, 160.0, kind="pipe", penalty=45.0)
            main_segs_drawn += 1
        # West supply main riser up from thermal entrance + roof expansion tank in west open utility zone (west of axis bubbles!)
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
        et_dev_p = next((dv for dv in model.devices if dv.kind == "expansion_tank"), None)
        z_et_p = (et_dev_p.xyz_mm[2] / 1000.0) if et_dev_p and et_dev_p.xyz_mm[2] > 0 else (roof_z_p + 1.5)
        z_supp_p = (supp_segs[0].start_xyz_mm[2] / 1000.0) if supp_segs and abs(supp_segs[0].start_xyz_mm[2]) > 1e-3 else (roof_z_p - 0.5)
        add_hvac_text(msp, "高位膨胀水箱 V=0.15m³", et_x, et_y + 1080.0, height=270.0, align="CENTER")
        add_hvac_text(msp, f"(700×700×600, 底标高+{z_et_p:.3f})", et_x, et_y + 720.0, height=220.0, align="CENTER")
        supp_riser_lbl_5f = f"供水总立管{supp_main_dn}(自首层引来)"
        add_hvac_text(msp, supp_riser_lbl_5f, wx_start + 350.0, y_supp_main + 920.0, height=235.0, align="LEFT")
        placer.add_box(estimate_text_box_mm(supp_riser_lbl_5f, wx_start + 350.0, y_supp_main + 920.0, 235.0, align="LEFT", pad=60.0), kind="text", penalty=1e6)

        # 2 Square compensators & fixed anchors along supply main
        if len(x_axes) >= 8:
            for comp_x in (0.5 * (x_axes[2] + x_axes[3]), 0.5 * (x_axes[5] + x_axes[6])):
                msp.add_blockref("HVAC_SQUARE_COMP", (comp_x, y_supp_main), dxfattribs={"layer": "HVAC-EQUIP", "xscale": 520.0, "yscale": 460.0})
                placer.add_box((comp_x - 420.0, y_supp_main - 100.0, comp_x + 420.0, y_supp_main + 500.0), kind="equip", penalty=60.0)
            for anc_x in (x_axes[1], x_axes[4], x_axes[7]):
                msp.add_blockref("HVAC_ANCHOR_FIXED", (anc_x, y_supp_main), dxfattribs={"layer": "HVAC-EQUIP", "xscale": 340.0, "yscale": 340.0})

        # Connect supply main tees to all 16 risers
        for r in model.risers:
            rx = bx0 + r.x_mm + r.supply_offset_dx_mm
            ry = by0 + r.y_mm
            msp.add_line((rx, y_supp_main), (rx, ry), dxfattribs={"layer": "HVAC-BRANCH-SUPP"})
            placer.add_segment(rx, y_supp_main, rx, ry, 100.0, kind="pipe", penalty=30.0)
            v_y = y_supp_main + (650.0 if ry > y_supp_main else -650.0)
            msp.add_blockref("HVAC_VALVE_GATE", (rx, v_y), dxfattribs={"layer": "HVAC-VALVE", "xscale": 280.0, "yscale": 280.0, "rotation": 90.0})

        # Annotate supply main DN & slope cleanly in corridor (below y_supp_main so corridor north wall stays clear!)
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
        _draw_slope_callout_1to100(msp, slope_x, y_supp_main + 320.0, f"i={supp_slope_s} 供水干管(吊顶内+{z_supp_p:.3f})", "east")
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
            # East-end reverse-return loop U-turn connection (`h8` -> `Z1`)
            east_x = max(wx0, wx1)
            msp.add_line((east_x, y_retn_main), (east_x, y_total_retn), dxfattribs={"layer": "HVAC-PIPE-RETN-TOTAL"})

        # Thermal Entrance Unit & Circulating Pumps placed cleanly west of left axis bubbles & vertical dimensions!
        ent_x0, ent_y0 = bx0 - 9100.0, y_corr_south - 200.0
        ent_x1, ent_y1 = bx0 - 5200.0, y_corr_north + 450.0
        ent_cx = 0.5 * (ent_x0 + ent_x1)
        msp.add_lwpolyline([(ent_x0, ent_y0), (ent_x1, ent_y0), (ent_x1, ent_y1), (ent_x0, ent_y1)], close=True, dxfattribs={"layer": "HVAC-EQUIP"})
        placer.add_box((ent_x0 - 400.0, ent_y0 - 800.0, ent_x1 + 400.0, ent_y1 + 900.0), kind="equip", penalty=95.0)
        # Supply pipe from entrance -> main vertical supply riser up to 5F
        wx_riser_up = bx0 + 450.0
        msp.add_line((ent_x1, y_supp_main), (wx_riser_up, y_supp_main), dxfattribs={"layer": "HVAC-PIPE-SUPP"})
        msp.add_circle((wx_riser_up, y_supp_main), 210.0, dxfattribs={"layer": "HVAC-RISER-SUPP"})
        # Return Z1 into entrance + 2 inline pumps symbol
        wx_z1_end = bx0 + (tot_segs[0].end_xyz_mm[0] if tot_segs else 0.0)
        msp.add_line((wx_z1_end, y_total_retn), (ent_x1, y_total_retn), dxfattribs={"layer": "HVAC-PIPE-RETN-TOTAL"})
        for py_off in (-260.0, 260.0):
            msp.add_circle((ent_cx + 600.0, y_total_retn + py_off), 220.0, dxfattribs={"layer": "HVAC-EQUIP"})
        msp.add_blockref("HVAC_VALVE_GATE", (ent_x1 - 450.0, y_supp_main), dxfattribs={"layer": "HVAC-VALVE", "xscale": 320.0, "yscale": 320.0})
        msp.add_blockref("HVAC_VALVE_GATE", (ent_x1 - 450.0, y_total_retn), dxfattribs={"layer": "HVAC-VALVE", "xscale": 320.0, "yscale": 320.0})
        add_hvac_text(msp, "热力入口装置(热量表DN50/过滤器/压差阀)", ent_cx, ent_y1 + 360.0, height=245.0, align="CENTER")
        add_hvac_text(msp, "循环泵2台(一用一备 Q=6.3m³/h,H=6m)", ent_cx, ent_y0 - 460.0, height=235.0, align="CENTER")
        supp_riser_lbl_1f = f"供水总立管{supp_main_dn}(引上至{_floor_zh_name(max_fl_p)})"
        add_hvac_text(msp, supp_riser_lbl_1f, wx_riser_up + 320.0, y_supp_main + 240.0, height=230.0, align="LEFT")
        placer.add_box(estimate_text_box_mm(supp_riser_lbl_1f, wx_riser_up + 320.0, y_supp_main + 240.0, 230.0, align="LEFT", pad=60.0), kind="text", penalty=1e6)

        # Compensators, anchors & low-point drain on return mains
        if len(x_axes) >= 8:
            for comp_x in (0.5 * (x_axes[2] + x_axes[3]), 0.5 * (x_axes[5] + x_axes[6])):
                msp.add_blockref("HVAC_SQUARE_COMP", (comp_x, y_total_retn), dxfattribs={"layer": "HVAC-EQUIP", "xscale": 480.0, "yscale": 380.0, "rotation": 180.0})
            for anc_x in (x_axes[1], x_axes[4], x_axes[7]):
                msp.add_blockref("HVAC_ANCHOR_FIXED", (anc_x, y_retn_main), dxfattribs={"layer": "HVAC-EQUIP", "xscale": 300.0, "yscale": 300.0})

        # Connect return main tees to all 16 risers (with DN20 self-operated balancing valve!)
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
        z1_lbl_x = (
            0.5 * (x_axes[3] + x_axes[5])
            if len(x_axes) >= 6
            else (0.5 * (x_axes[0] + x_axes[-1]) if x_axes else bx0 + 5000.0)
        )
        z1_plan_lbl = f"总回水管 {z1_id}: {z1_dn} (L={z1_len_s}m, i={z1_slope_s} 同程折返, 地沟{z1_elev_m:+.3f})"
        add_hvac_text(msp, z1_plan_lbl, z1_lbl_x, y_total_retn - 380.0, height=240.0, align="CENTER")
        placer.add_box(estimate_text_box_mm(z1_plan_lbl, z1_lbl_x, y_total_retn - 380.0, 240.0, align="CENTER", pad=60.0), kind="text", penalty=1e6)

    # 2. Draw All Radiators First, then Risers (or separate vertical bands so Riser Labels & Radiator Labels never kiss!)
    # Draw Riser Circles first so branch pipes land on them cleanly
    for r in model.risers:
        sx_r = bx0 + r.x_mm + r.supply_offset_dx_mm
        rx_r = bx0 + r.x_mm + r.return_offset_dx_mm
        ry = by0 + r.y_mm
        rad_c = 135.0
        msp.add_circle((sx_r, ry), rad_c, dxfattribs={"layer": "HVAC-RISER-SUPP"})
        msp.add_circle((rx_r, ry), rad_c, dxfattribs={"layer": "HVAC-RISER-RETN"})
        placer.add_box((min(sx_r, rx_r) - rad_c, ry - rad_c, max(sx_r, rx_r) + rad_c, ry + rad_c), kind="riser", penalty=85.0)

    # 3. Draw All Radiators on This Floor, Supply/Return DN15 Branches, TRV/Lockshield Valves, & Section Labels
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

        # Orthogonal L-shaped DN15 branch routing from riser to radiator
        msp.add_lwpolyline([(rs_x, r_y), (rs_x, supp_pt[1]), supp_pt], close=False, dxfattribs={"layer": "HVAC-BRANCH-SUPP"})
        msp.add_lwpolyline([retn_pt, (rr_x, retn_pt[1]), (rr_x, r_y)], close=False, dxfattribs={"layer": "HVAC-BRANCH-RETN"})
        placer.add_segment(rs_x, supp_pt[1], supp_pt[0], supp_pt[1], 60.0, kind="pipe", penalty=25.0)
        placer.add_segment(rr_x, retn_pt[1], retn_pt[0], retn_pt[1], 60.0, kind="pipe", penalty=25.0)

        # TRV on supply branch & Lockshield on return branch near radiator
        trv_x = supp_pt[0] - 240.0 if rs_x < supp_pt[0] else supp_pt[0] + 240.0
        lck_x = retn_pt[0] - 240.0 if rr_x < retn_pt[0] else retn_pt[0] + 240.0
        msp.add_blockref("HVAC_VALVE_TRV", (trv_x, supp_pt[1]), dxfattribs={"layer": "HVAC-VALVE", "xscale": 210.0, "yscale": 210.0})
        msp.add_blockref("HVAC_VALVE_LOCK", (lck_x, retn_pt[1]), dxfattribs={"layer": "HVAC-VALVE", "xscale": 200.0, "yscale": 200.0})

        # Radiator section & group label (for 2-4F explicitly state 2F/3F/4F!)
        grp_txt = "+".join(str(g) for g in rad.group_sections) if len(rad.group_sections) > 1 else f"{rad.total_sections}"
        if plan_mode == "standard_2_4f":
            std_hi = max(2, max_fl_p - 1)
            std_tag = f"2～{std_hi}F" if std_hi > 2 else "2F"
            rad_label = f"{std_tag}:{grp_txt}片" if not rad.is_corridor else f"走廊{std_tag}:{grp_txt}片"
        else:
            rad_label = f"[{rad.room_id}]{grp_txt}片(DN15)" if not rad.is_corridor else f"走廊:{grp_txt}片(DN15)"

        is_end_bay_south = (not rad.is_corridor) and (rad.y_mm < 2500.0) and (rad.x_mm < 5900.0 or rad.x_mm > 53100.0)
        if rad.is_corridor:
            rad_cands = [(0.0, 620.0), (500.0, 620.0), (-500.0, 620.0), (0.0, 920.0)]
        elif is_end_bay_south:
            # Place restroom radiator labels cleanly outside the south wall so toilet stall lines never clutter B&W print!
            rad_cands = [(0.0, -1050.0), (0.0, -1400.0), (450.0, -1050.0), (-450.0, -1050.0)]
        elif rad.y_mm > 9000.0:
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

    # 3b. Place Riser Callouts (`L1(DN20)`..`L16(DN15)`) in distinct vertical band (+/-1850mm) clear of radiator labels!
    for r in model.risers:
        ry = by0 + r.y_mm
        dn_top = r.diameters_by_segment.get("5F_to_4F", "DN20")
        riser_lbl = f"{r.riser_id}({dn_top})"
        dy_sign = -1.0 if r.y_mm > 9000.0 else 1.0
        is_end_bay = r.x_mm < 5900.0 or r.x_mm > 53100.0
        if is_end_bay and dy_sign > 0:
            # In end-bay restrooms, place L13..L16 callouts outside south wall below radiator label or just inside clear corner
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

    # 4. Add concise on-sheet Engineering Key Notes & Legend Strip in open lower-left margin
    note_x = sx0 + 4200.0
    note_y = sy0 + 7800.0
    rad_model_short = str(model.parameters.get("radiator_model_short", "铸铁四柱760型"))
    custom_sheet_notes = dict(model.parameters.get("sheet_notes") or {}).get(plan_mode)
    if custom_sheet_notes:
        sheet_notes = [f"本图说明（{drawing_no} {sheet_title}）：", *[str(x) for x in custom_sheet_notes]]
    else:
        flr_grp_cnt = sum(len(r.group_sections) for r in floor_rads)
        flr_sec_cnt = sum(r.total_sections for r in floor_rads)
        sheet_notes = [
            f"本图说明（{drawing_no} {sheet_title}）：",
            f"1. 本图尺寸均以毫米(mm)计，标高以米(m)计；散热器选用 {rad_model_short}，窗下明装（同侧上进下出）。",
            "2. 每组散热器供水支管设 DN15 直通温控阀，回水支管设 DN15 锁闭调节阀，支管管径 DN15，坡度 i=0.01 坡向立管；片数>20片处分两组串联。",
            f"3. 本层共布置散热器 {flr_grp_cnt} 组、合计 {flr_sec_cnt} 片；各立管及干管管径、标高与阀门配置详系统轴测图及设计说明。",
        ]

    for li, ln_txt in enumerate(sheet_notes):
        add_hvac_text(
            msp,
            ln_txt,
            note_x,
            note_y - li * 540.0,
            height=300.0 if li == 0 else 250.0,
            style="HVAC_TITLE" if li == 0 else "HVAC_TEXT",
            align="LEFT",
        )

    attach_sheet_metadata(
        doc,
        msp,
        "hvac_sheet_summary",
        {
            "drawing_no": drawing_no,
            "sheet_title": sheet_title,
            "plan_mode": plan_mode,
            "riser_count": len(model.risers),
            "radiator_stations_drawn": len(floor_rads),
            "radiator_groups_per_floor": sum(len(r.group_sections) for r in floor_rads),
            "radiator_sections_per_floor": sum(r.total_sections for r in floor_rads),
            "main_segments_drawn": main_segs_drawn,
        },
    )

    out = Path(output_dxf_path).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    doc.audit()
    doc.saveas(out)
    return {
        "dxf_path": str(out),
        "drawing_no": drawing_no,
        "sheet_bounds_mm": [sx0, sy0, sx1, sy1],
        "paper_size_mm": [841.0, 594.0],
        "radiator_stations": len(floor_rads),
        "radiator_sections": sum(r.total_sections for r in floor_rads),
    }


def generate_hvac_axonometric_sheet(
    model: HeatingNetworkModel,
    output_dxf_path: Path,
    *,
    drawing_no: str = "暖施-04",
    sheet_title: str = "供暖系统轴测图（正面斜二测）",
) -> dict[str, Any]:
    """Generate a full, zero-omission GB/T 50114-2010 oblique axonometric (`正面斜二测`) system diagram on A0."""
    # Use A0 landscape in paper mm (1189 x 841 mm) for crisp, roomy layout of all 16 risers x 5 floors + 15 corridor groups
    sheet_w, sheet_h = 1189.0, 841.0
    doc = ezdxf.new("R2010", setup=True)
    ensure_hvac_linetypes_layers_and_styles(doc, scale_denom=1.0)
    doc.header["$LTSCALE"] = 0.35
    doc.header["$EXTMIN"] = (0.0, 0.0, 0.0)
    doc.header["$EXTMAX"] = (sheet_w, sheet_h, 0.0)
    msp = doc.modelspace()

    # Sheet frame & title block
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

    cx_hdr = 0.5 * (ix0 + ix1)
    riser_hdr_span = (
        f"{model.risers[0].riser_id}～{model.risers[-1].riser_id}"
        if len(model.risers) >= 2
        else (model.risers[0].riser_id if model.risers else "全楼")
    )
    add_hvac_text(msp, f"{sheet_title}（{riser_hdr_span} 全系统完整表达）", cx_hdr, iy1 - 12.0, height=6.5, style="HVAC_TITLE", align="CENTER")
    msp.add_line((cx_hdr - 76.0, iy1 - 15.0), (cx_hdr + 76.0, iy1 - 15.0), dxfattribs={"layer": "FRAME"})

    floors_list, z_by_floor, story_h_m, roof_z_m = _derive_model_floor_profile(model)
    max_floor = floors_list[-1]

    supp_segs = [s for s in model.pipe_segments if s.role == "supply_main"]
    retn_segs = [s for s in model.pipe_segments if s.role == "return_main"]
    tot_segs = [s for s in model.pipe_segments if s.role == "total_return_main"]

    # Derive main-pipe node X positions dynamically from risers grouped by bay_index
    bays_map: dict[int, list[RiserGroupNode]] = {}
    for r_item in model.risers:
        bays_map.setdefault(r_item.bay_index, []).append(r_item)
    node_x_mm = [
        sum(rv.x_mm for rv in bays_map[b_idx]) / len(bays_map[b_idx])
        for b_idx in sorted(bays_map)
    ]
    b_len_mm = float(model.building_grid.get("building_length_mm", max((r.x_mm for r in model.risers), default=50000.0) + 3000.0))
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
    et_dev_ax = next((dv for dv in model.devices if dv.kind == "expansion_tank"), None)
    raw_et_z_m = (
        et_dev_ax.xyz_mm[2] / 1000.0
        if et_dev_ax is not None and et_dev_ax.xyz_mm[2] > 0
        else (max(roof_z_m, z_supp) + 1.50)
    )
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
    x_line_right_mm = max(b_len_mm + 2500.0, 15000.0)
    for _, zm, el_txt in floor_elevs:
        p_l = proj(-2500.0, 0.0, zm)
        p_r = proj(x_line_right_mm, 0.0, zm)
        msp.add_line(p_l, p_r, dxfattribs={"layer": "THIN"})
        # Elevation triangle marker at right
        mx, my = p_r[0] + 4.0, p_r[1]
        msp.add_lwpolyline([(mx, my), (mx - 2.0, my + 2.8), (mx + 2.0, my + 2.8)], close=True, dxfattribs={"layer": "HVAC-DIM"})
        msp.add_line((mx + 2.0, my + 2.8), (mx + 18.0, my + 2.8), dxfattribs={"layer": "HVAC-DIM"})
        add_hvac_text(msp, el_txt, mx + 2.5, my + 3.6, height=2.6, align="LEFT")

    ent_riser_ax = next((s for s in model.pipe_segments if s.role == "entrance_supply_riser"), None)
    supp_main_dn_ax = ent_riser_ax.dn if ent_riser_ax else (supp_segs[0].dn if supp_segs else "DN65")
    supp_slope_ax = f"{supp_segs[0].slope:g}" if supp_segs else "0.003"
    tg_ax = float(model.parameters.get("supply_temp_c", 75))
    th_ax = float(model.parameters.get("return_temp_c", 50))
    tot_segs_ax = [s for s in model.pipe_segments if s.role == "total_return_main"]
    z1_seg_ax = next((s for s in model.pipe_segments if s.segment_id.upper() == "Z1"), None) or (tot_segs_ax[0] if tot_segs_ax else None)
    z1_id_ax = z1_seg_ax.segment_id if z1_seg_ax else "Z1"
    z1_dn_ax = z1_seg_ax.dn if z1_seg_ax else "DN65"
    z1_len_ax = f"{z1_seg_ax.nominal_length_m:g}" if z1_seg_ax else "57.6"
    z1_slope_ax = f"{z1_seg_ax.slope:g}" if z1_seg_ax else "0.003"
    z1_elev_ax = (z1_seg_ax.start_xyz_mm[2] / 1000.0) if z1_seg_ax else -0.65
    retn_elev_ax = (retn_segs[0].start_xyz_mm[2] / 1000.0) if retn_segs else -0.50
    retn_span_ax = (
        f"{retn_segs[0].segment_id}～{retn_segs[-1].segment_id}"
        if len(retn_segs) >= 2
        else (retn_segs[0].segment_id if retn_segs else "h1～h8")
    )

    # Main vertical supply riser from Thermal Entrance up to z_supp (label placed to RIGHT at lower-mid height, separated from expansion pipe!)
    p_ent_supp_bot = proj(x_ent_mm, y_corr_plane, z_retn)
    p_ent_supp_top = proj(x_ent_mm, y_corr_plane, z_supp)
    msp.add_line(p_ent_supp_bot, p_ent_supp_top, dxfattribs={"layer": "HVAC-PIPE-SUPP"})
    add_hvac_text(
        msp,
        f"入口供水总立管 {supp_main_dn_ax} ({tg_ax:g}℃, 引上至{_floor_zh_name(max_floor)})",
        p_ent_supp_bot[0] + 3.4,
        0.62 * p_ent_supp_bot[1] + 0.38 * p_ent_supp_top[1],
        height=2.55,
        rotation=90.0,
        align="CENTER",
    )

    # Place 2 Square Compensators at 32% along bays (1->2) and (5->6) so they stay clear of segment midpoint DN labels!
    comp_seg_indices = {2, 6} if len(supp_segs) >= 7 else set()
    for comp_idx in sorted(comp_seg_indices):
        xa_c, xb_c = [x_ent_mm, *node_x_mm][comp_idx], [x_ent_mm, *node_x_mm][comp_idx + 1]
        comp_xm = xa_c + 0.30 * (xb_c - xa_c)
        pc = proj(comp_xm, y_corr_plane, z_supp)
        msp.add_blockref("HVAC_SQUARE_COMP", pc, dxfattribs={"layer": "HVAC-EQUIP", "xscale": 5.5, "yscale": 4.5})
        add_hvac_text(msp, "方形补偿器", pc[0], pc[1] - 3.6, height=2.05, align="CENTER")

    # Supply main segments g1..g8
    g_xs = [x_ent_mm, *node_x_mm]
    for idx, seg in enumerate(supp_segs):
        xa, xb = (g_xs[idx], g_xs[idx + 1]) if idx + 1 < len(g_xs) else (seg.start_xyz_mm[0], seg.end_xyz_mm[0])
        pa, pb = proj(xa, y_corr_plane, z_supp), proj(xb, y_corr_plane, z_supp)
        msp.add_line(pa, pb, dxfattribs={"layer": "HVAC-PIPE-SUPP"})
        t_pos = 0.66 if idx in comp_seg_indices else 0.50
        mx = pa[0] + t_pos * (pb[0] - pa[0])
        my = pa[1] + t_pos * (pb[1] - pa[1])
        add_hvac_text(msp, f"{seg.segment_id} {seg.dn}", mx, my + 2.6, height=2.3, align="CENTER")

    # Slope & elevation callouts on Supply Main + Fixed Anchors + Main Air Vent (works for any bay count >= 1!)
    sm_mid_x = (
        0.5 * (node_x_mm[2] + node_x_mm[3])
        if len(node_x_mm) >= 4
        else (0.5 * (node_x_mm[0] + node_x_mm[-1]) if node_x_mm else 0.0)
    )
    p_sm_mid = proj(sm_mid_x, y_corr_plane, z_supp)
    msp.add_line((p_sm_mid[0] - 8.0, p_sm_mid[1] + 7.2), (p_sm_mid[0] + 8.0, p_sm_mid[1] + 8.0), dxfattribs={"layer": "HVAC-ANNO"})
    msp.add_line((p_sm_mid[0] + 8.0, p_sm_mid[1] + 8.0), (p_sm_mid[0] + 5.2, p_sm_mid[1] + 8.9), dxfattribs={"layer": "HVAC-ANNO"})
    add_hvac_text(msp, f"供水干管 {tg_ax:g}℃ (标高+{raw_supp_z_m:.3f}, i={supp_slope_ax} 坡向高点排气)", p_sm_mid[0], p_sm_mid[1] + 9.2, height=2.6, align="CENTER")

    vent_x = node_x_mm[-1] if node_x_mm else b_len_mm
    p_vent_main = proj(vent_x, y_corr_plane, z_supp)
    msp.add_blockref("HVAC_AIR_VENT", p_vent_main, dxfattribs={"layer": "HVAC-VALVE", "xscale": 4.2, "yscale": 4.2})
    add_hvac_text(msp, "干管最高点自动排气阀DN15", p_vent_main[0] + 3.0, p_vent_main[1] + 4.0, height=2.3, align="LEFT")

    anchor_xs = (
        (node_x_mm[0], node_x_mm[len(node_x_mm) // 2], node_x_mm[-1])
        if len(node_x_mm) >= 3
        else tuple(node_x_mm[:1])
    )
    for anc_xm in anchor_xs:
        pa_f = proj(anc_xm + 1200.0, y_corr_plane, z_supp)
        msp.add_blockref("HVAC_ANCHOR_FIXED", pa_f, dxfattribs={"layer": "HVAC-EQUIP", "xscale": 3.2, "yscale": 3.2})

    # Return main segments h1..h8 (west-to-east same direction as supply, sitting cleanly in trench band below 1F ±0.000!)
    h_xs = [*node_x_mm, x_east_turn_mm]
    for idx, seg in enumerate(retn_segs):
        xa, xb = (h_xs[idx], h_xs[idx + 1]) if idx + 1 < len(h_xs) else (seg.start_xyz_mm[0], seg.end_xyz_mm[0])
        pa, pb = proj(xa, y_corr_plane, z_retn), proj(xb, y_corr_plane, z_retn)
        msp.add_line(pa, pb, dxfattribs={"layer": "HVAC-PIPE-RETN"})
        mx, my = 0.5 * (pa[0] + pb[0]), 0.5 * (pa[1] + pb[1])
        dx_lbl = 9.5 if idx in {0, 4} else 0.0
        add_hvac_text(msp, f"{seg.segment_id} {seg.dn}", mx + dx_lbl, my + 1.9, height=2.15, align="CENTER")

    # East-end foldback & Total Return Main Z1 (DN65, L=57.6m, east-to-west back to Thermal Entrance!)
    p_east_h8 = proj(x_east_turn_mm, y_corr_plane, z_retn)
    p_east_z1 = proj(x_east_turn_mm, y_corr_plane, z_tot_retn)
    p_west_z1 = proj(x_ent_mm, y_corr_plane, z_tot_retn)
    msp.add_line(p_east_h8, p_east_z1, dxfattribs={"layer": "HVAC-PIPE-RETN-TOTAL"})
    msp.add_line(p_east_z1, p_west_z1, dxfattribs={"layer": "HVAC-PIPE-RETN-TOTAL"})
    # Drain valve at east/west low point
    msp.add_line(p_east_z1, (p_east_z1[0] + 6.0, p_east_z1[1]), dxfattribs={"layer": "HVAC-PIPE-RETN"})
    msp.add_blockref("HVAC_VALVE_GATE", (p_east_z1[0] + 3.5, p_east_z1[1]), dxfattribs={"layer": "HVAC-VALVE", "xscale": 2.8, "yscale": 2.8})
    add_hvac_text(msp, "泄水阀DN20", p_east_z1[0] + 6.8, p_east_z1[1] - 0.8, height=2.2, align="LEFT")

    # Place Z1 callout in wide open central span below Z1 so it stays 100% clear of south riser badges!
    if len(node_x_mm) >= 5:
        z1_cx = 0.5 * (proj(node_x_mm[3], y_corr_plane, z_tot_retn)[0] + proj(node_x_mm[4], y_corr_plane, z_tot_retn)[0])
    else:
        z1_cx = 0.5 * (p_east_z1[0] + p_west_z1[0])
    z1_cy = p_east_z1[1]
    msp.add_line((z1_cx + 9.0, z1_cy - 2.4), (z1_cx - 9.0, z1_cy - 3.0), dxfattribs={"layer": "HVAC-ANNO"})
    msp.add_line((z1_cx - 9.0, z1_cy - 3.0), (z1_cx - 6.2, z1_cy - 2.0), dxfattribs={"layer": "HVAC-ANNO"})
    add_hvac_text(
        msp,
        f"同程折返总回水管 {z1_id_ax}: {z1_dn_ax}, L={z1_len_ax}m, {th_ax:g}℃ (地沟{z1_elev_ax:+.3f}, i={z1_slope_ax} 坡向入口；回水干管{retn_span_ax}标高{retn_elev_ax:+.3f})",
        z1_cx,
        z1_cy - 6.2,
        height=2.35,
        align="CENTER",
    )

    # 3. Thermal Entrance Box (bottom-left) & Roof Expansion Tank (top-left, bottom +18.000m)
    tx_b, ty_b = p_west_z1[0] - 86.0, p_west_z1[1] - 18.0
    tw_b, th_b = 74.0, 42.0
    msp.add_lwpolyline([(tx_b, ty_b), (tx_b + tw_b, ty_b), (tx_b + tw_b, ty_b + th_b), (tx_b, ty_b + th_b)], close=True, dxfattribs={"layer": "HVAC-EQUIP"})
    msp.add_line((tx_b + tw_b, p_ent_supp_bot[1]), p_ent_supp_bot, dxfattribs={"layer": "HVAC-PIPE-SUPP"})
    msp.add_line(p_west_z1, (tx_b + tw_b, p_west_z1[1]), dxfattribs={"layer": "HVAC-PIPE-RETN-TOTAL"})
    add_hvac_text(msp, "热力入口装置 (首层西端)", tx_b + 0.5 * tw_b, ty_b + th_b - 6.5, height=3.0, style="HVAC_TITLE", align="CENTER")
    add_hvac_text(msp, f"热量表DN50 · Y型过滤器{z1_dn_ax}×2", tx_b + 0.5 * tw_b, ty_b + th_b - 13.5, height=2.3, align="CENTER")
    add_hvac_text(msp, "自力式压差控制阀DN50 (Δp=20kPa)", tx_b + 0.5 * tw_b, ty_b + th_b - 19.5, height=2.3, align="CENTER")
    add_hvac_text(msp, "立式管道泵 2台(一用一备,变频)", tx_b + 0.5 * tw_b, ty_b + th_b - 26.0, height=2.3, align="CENTER")
    add_hvac_text(msp, "Q=6.3m³/h, H=6.0m, N=0.55kW", tx_b + 0.5 * tw_b, ty_b + th_b - 32.0, height=2.2, align="CENTER")
    add_hvac_text(msp, f"外网 {tg_ax:g}/{th_ax:g}℃ 低温热水 (G=5.20t/h)", tx_b + 0.5 * tw_b, ty_b + 3.5, height=2.2, align="CENTER")

    # Roof Elevated Expansion Tank with expansion pipe connected to pump suction on Z1!
    p_et = proj(x_ent_mm - 3600.0, y_corr_plane, z_et_m)
    et_w, et_h = 26.0, 18.0
    msp.add_lwpolyline(
        [(p_et[0] - 0.5 * et_w, p_et[1]), (p_et[0] + 0.5 * et_w, p_et[1]), (p_et[0] + 0.42 * et_w, p_et[1] + et_h), (p_et[0] - 0.42 * et_w, p_et[1] + et_h)],
        close=True,
        dxfattribs={"layer": "HVAC-EQUIP"},
    )
    # Expansion pipe down to pump suction (Z1), clearly offset 9.5mm left of vertical supply riser!
    p_suction = (p_west_z1[0] - 9.5, p_west_z1[1])
    msp.add_lwpolyline([(p_et[0], p_et[1]), (p_suction[0], p_et[1] - 6.0), p_suction], close=False, dxfattribs={"layer": "HVAC-PIPE-RETN"})
    add_hvac_text(msp, "方形高位膨胀水箱 V=0.15m³ (700×700×600)", p_et[0], p_et[1] + et_h + 4.5, height=2.6, style="HVAC_TITLE", align="CENTER")
    add_hvac_text(msp, f"箱底标高 +{z_et_m:.3f} (高于系统最高点1.5m；设溢流/信号/循环/浮球补水管)", p_et[0], p_et[1] + et_h + 1.2, height=2.15, align="CENTER")
    add_hvac_text(
        msp,
        "膨胀管DN25接循环水泵入口(定压点)",
        p_suction[0] - 3.0,
        0.38 * p_suction[1] + 0.62 * p_et[1],
        height=2.3,
        rotation=90.0,
        align="CENTER",
    )

    # 4. ALL 16 Double-Pipe Risers (L1~L16) + All 80 Room Radiators + 15 Corridor Radiators (95 stations = 155 groups = 2049 sections!)
    # Space same-bay co-planar risers (e.g. paired end-bay restroom risers) in axonometric X so they never overlap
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
    rads_drawn_by_floor: dict[int, int] = {fl: 0 for fl in floors_list}
    story_paper_h = story_h_m * kz
    rad_box_h = min(9.2, max(4.8, 0.50 * story_paper_h))
    corr_box_h = min(7.6, max(4.2, 0.42 * story_paper_h))

    for r in model.risers:
        risers_drawn += 1
        rx_ax = axon_x_override.get(r.riser_id, r.x_mm)
        ry_ax = y_north_row if r.side == "north" else y_south_row
        pair_dx_paper = 1.45  # Clear 1.45 mm paper separation between supply riser (left) and return riser (right)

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
        z_top_r = z_by_floor.get(max_r_fl, (max_r_fl - 1) * story_h_m) + 0.65
        p_bot_s_base = proj(rx_ax, ry_ax, z_bot_s)
        p_bot_s = (p_bot_s_base[0] - 0.5 * pair_dx_paper, p_bot_s_base[1])
        p_top_r_base = proj(rx_ax, ry_ax, z_top_r)
        p_top_r = (p_top_r_base[0] + 0.5 * pair_dx_paper, p_top_r_base[1])

        msp.add_line(p_top_s, p_bot_s, dxfattribs={"layer": "HVAC-RISER-SUPP"})
        msp.add_line(p_top_r, p_bot_r, dxfattribs={"layer": "HVAC-RISER-RETN"})

        # Top DN15 automatic air vent + gate valve; bottom DN20 self-operated balancing valve + gate valve + drain
        msp.add_blockref("HVAC_AIR_VENT", p_top_s, dxfattribs={"layer": "HVAC-VALVE", "xscale": 2.6, "yscale": 2.6})
        msp.add_blockref("HVAC_VALVE_GATE", (p_top_s[0], p_top_s[1] - 3.2), dxfattribs={"layer": "HVAC-VALVE", "xscale": 2.0, "yscale": 2.0, "rotation": 90.0})
        msp.add_blockref("HVAC_VALVE_BAL", (p_bot_r[0], p_bot_r[1] + 3.5), dxfattribs={"layer": "HVAC-VALVE", "xscale": 2.2, "yscale": 2.2, "rotation": 90.0})

        # Riser ID callout badge & diameter transitions
        dn_54 = r.diameters_by_segment.get(f"{max_r_fl}F_to_{max(1, max_r_fl - 1)}F") or r.diameters_by_segment.get("5F_to_4F", "DN20")
        dn_32 = r.diameters_by_segment.get("3F_to_2F", "DN15")
        if r.side == "north":
            tag_pt = (p_top_s[0] + 0.7, p_top_s[1] + 5.8)
        else:
            # Place south riser badges cleanly below Z1 with a thin vertical leader stem!
            tag_pt = (p_bot_r[0] - 0.7, p_east_z1[1] - 7.5)
            msp.add_line((p_bot_r[0], p_bot_r[1]), (tag_pt[0], tag_pt[1] + 3.3), dxfattribs={"layer": "THIN"})
        msp.add_circle(tag_pt, 3.3, dxfattribs={"layer": "HVAC-ANNO"})
        add_hvac_text(msp, r.riser_id, tag_pt[0], tag_pt[1], height=2.5, style="HVAC_TITLE", align="MIDDLE_CENTER")

        # Annotate vertical riser pipe diameters (upper vs lower segments)
        hi_ref_fl = max(1, max_r_fl - 1)
        lo_ref_fl = min(2, max_r_fl)
        p_dn_hi = proj(rx_ax, ry_ax, z_by_floor.get(hi_ref_fl, (hi_ref_fl - 1) * story_h_m) + 1.7)
        p_dn_lo = proj(rx_ax, ry_ax, z_by_floor.get(lo_ref_fl, (lo_ref_fl - 1) * story_h_m) + 1.7)
        add_hvac_text(msp, dn_54, p_dn_hi[0] - 1.5, p_dn_hi[1], height=1.85, align="RIGHT")
        if dn_32 != dn_54 and hi_ref_fl != lo_ref_fl:
            add_hvac_text(msp, dn_32, p_dn_lo[0] - 1.5, p_dn_lo[1], height=1.85, align="RIGHT")

        # Draw radiators across ALL served floors for this riser
        for flr in riser_floors:
            rads_here = rads_by_riser_floor.get((r.riser_id, flr), [])
            for rad in rads_here:
                z_flr = float(rad.z_floor_m) if rad.z_floor_m is not None else z_by_floor.get(flr, (flr - 1) * story_h_m)
                rad_stations_drawn += 1
                rad_sections_drawn += rad.total_sections
                rads_drawn_by_floor[flr] = rads_drawn_by_floor.get(flr, 0) + 1
                if not rad.is_corridor:
                    # Room radiator to the right of its riser pair
                    p_base = proj(rx_ax, ry_ax, z_flr)
                    rx0 = p_base[0] + 3.8
                    ry0 = p_base[1] + min(4.2, 0.16 * story_paper_h)
                    rw, rh = (11.5 if len(rad.group_sections) > 1 else 8.2), rad_box_h
                    msp.add_lwpolyline([(rx0, ry0), (rx0 + rw, ry0), (rx0 + rw, ry0 + rh), (rx0, ry0 + rh)], close=True, dxfattribs={"layer": "HVAC-RADIATOR"})
                    if len(rad.group_sections) > 1:
                        # Vertical split divider showing 2 series-connected groups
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
                    # Corridor 6-section radiator branching south/left from riser on corridor side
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
                    add_hvac_text(msp, "廊6片", 0.5 * (cx0 + cx1), cy0 + ch + 1.1, height=1.7, align="CENTER")

    # 5. Legend & Key System Notes at bottom-center/left
    leg_x, leg_y = 320.0, 44.0
    tot_grp_cnt = sum(len(rad.group_sections) for rad in model.radiators)
    tot_sec_cnt = sum(rad.total_sections for rad in model.radiators)
    tg = model.parameters.get("supply_temp_c", 75)
    th = model.parameters.get("return_temp_c", 50)
    q_kw = model.parameters.get("total_heat_load_kw", 0)
    g_kgh = model.parameters.get("design_flow_kg_h", 0)
    dp_kpa = model.parameters.get("most_unfavorable_dp_kpa", 0)
    rad_m_short = model.parameters.get("radiator_model_short", "铸铁散热器")
    riser_span_lbl = f"（{model.risers[0].riser_id}～{model.risers[-1].riser_id}）" if model.risers else ""
    notes_axon = [
        f"系统轴测图说明：1. 本系统为 {tg:g}/{th:g}℃ 低温热水、垂直双管、上供下回、同程式、机械循环系统，总热负荷 {q_kw}kW，设计流量 {g_kgh}kg/h，最不利环路总阻力 {dp_kpa}kPa。",
        f"2. 图中完整绘出全部 {len(model.risers)} 组双管立管{riser_span_lbl}，全楼共计 {tot_grp_cnt} 组、{tot_sec_cnt} 片 {rad_m_short}。",
        "3. 所有散热器支管均为 DN15（供水设 DN15 温控阀，回水设 DN15 锁闭阀，坡度 i=0.01 坡向立管）；各立管顶端设 DN15 自动排气阀，根部设 DN20 自力式平衡阀、检修闸阀及泄水丝堵。",
    ]
    for idx, nt in enumerate(notes_axon):
        add_hvac_text(msp, nt, leg_x, leg_y - idx * 6.5, height=2.45, align="LEFT")

    attach_sheet_metadata(
        doc,
        msp,
        "hvac_sheet_summary",
        {
            "drawing_no": drawing_no,
            "sheet_title": sheet_title,
            "plan_mode": "axonometric",
            "floor_count": max_floor,
            "roof_elevation_m": roof_z_m,
            "riser_count": risers_drawn,
            "radiator_stations_drawn": rad_stations_drawn,
            "radiators_drawn_by_floor": {str(k): v for k, v in sorted(rads_drawn_by_floor.items())},
            "total_radiator_sections_drawn": rad_sections_drawn,
        },
    )

    out = Path(output_dxf_path).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    doc.audit()
    doc.saveas(out)
    return {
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
    add_hvac_text(msp, title, x0 + 0.5 * total_w, y_after_title + 0.5 * title_h, height=3.1, style="HVAC_TITLE", align="MIDDLE_CENTER")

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
) -> dict[str, Any]:
    """Generate A1 (`841 x 594 mm`) Design Specification, GB/T 50114 Legend, Radiator Summary & Equipment Schedule."""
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

    # Bottom-right Title Block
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

    # Column 1 (Left: x = 33..278): Design Notes + Principal Design Parameters Table
    c1_x = 33.0
    cur_y = iy1 - 22.0
    add_hvac_text(msp, "一、设计依据、系统概况与施工安装说明", c1_x, cur_y, height=3.4, style="HVAC_TITLE", align="LEFT")
    cur_y -= 6.5
    for line in model.design_notes:
        chunks = _wrap_cjk_preserving_ascii(line, 33.5)
        for ch_idx, chunk in enumerate(chunks):
            prefix = "    " if ch_idx > 0 else ""
            add_hvac_text(msp, prefix + chunk, c1_x, cur_y, height=2.35, align="LEFT")
            cur_y -= 5.0
        cur_y -= 1.2

    raw_param_rows = model.parameters.get("parameter_table_rows")
    if raw_param_rows:
        param_rows = [(str(k), str(v)) for k, v in raw_param_rows]
    else:
        param_rows = [
            ("系统形式", str(model.parameters.get("system_type", "垂直双管、上供下回、同程式"))),
            ("采暖面积", f"{model.parameters.get('heated_area_m2', '—')} m²"),
            ("室外计算温度", f"tw = {model.parameters.get('outdoor_temp_c', '—')} ℃"),
            ("热媒参数", f"{model.parameters.get('supply_temp_c', 75)}/{model.parameters.get('return_temp_c', 50)} ℃"),
            ("总热负荷/流量", f"Q = {model.parameters.get('total_heat_load_kw', '—')} kW；G = {model.parameters.get('design_flow_kg_h', '—')} kg/h"),
            ("最不利环路阻力", f"{model.parameters.get('most_unfavorable_dp_kpa', '—')} kPa"),
        ]
    _draw_cad_table(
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

    # Column 2 (Center: x = 286..534): Graphical Legend + Riser/Floor Radiator Summary Table
    c2_x = 286.0
    leg_top = iy1 - 22.0
    leg_rows = [
        ("供水干管/支管", "粗实线 (75℃)"),
        ("回水干管/支管", "粗虚线 (50℃)"),
        ("同程总回水管 Z1", "粗点划线 (50℃折返)"),
        ("铸铁四柱760散热器", "TZ4-6-5 窗下明装"),
        ("散热器恒温控制阀", "DN15 直通温控阀"),
        ("锁闭调节阀 / 闸阀", "DN15 锁闭阀 / 检修阀"),
        ("自力式平衡阀", "DN20 立管初调节与稳压"),
        ("自动排气阀 / 固定支架", "DN15 排气 / 干管固定点"),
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
    # Draw real vector CAD graphics inside Column 0 of the Legend Table!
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
            msp.add_line((sx_l, ym), (sx_r, ym), dxfattribs={"layer": "HVAC-PIPE-RETN-TOTAL"})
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

    # Riser & Corridor Radiator Statistical Table computed dynamically from `model`
    floors_ordered = sorted({rad.floor for rad in model.radiators})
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
        title=f"四、全楼散热器立管及分层片数统计表（{model.parameters.get('radiator_code', 'TZ4-6-5')}）",
        row_h=6.2,
        text_h=2.15 if len(floor_keys) <= 6 else 1.90,
    )

    # Column 3 (Right: x = 542..824): Complete Equipment & Material Schedule + Discrepancy/Review Summary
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

    # Review & Verification Notes Box above Title Block in Column 3
    rev_y = sched_bot - 8.0
    add_hvac_text(msp, "六、设计复核与资料一致性备忘（审查记录）", c3_x, rev_y, height=3.1, style="HVAC_TITLE", align="LEFT")
    rev_y -= 5.8
    for d_idx, d_rec in enumerate(model.discrepancy_notes, start=1):
        txt_line = f"{d_idx}. {d_rec.get('summary_short', '')}"
        for wi, seg_txt in enumerate(_wrap_cjk_preserving_ascii(txt_line, 39.5)):
            add_hvac_text(msp, ("   " if wi > 0 else "") + seg_txt, c3_x, rev_y, height=2.15, align="LEFT")
            rev_y -= 4.6

    attach_sheet_metadata(
        doc,
        msp,
        "hvac_sheet_summary",
        {
            "drawing_no": drawing_no,
            "sheet_title": sheet_title,
            "plan_mode": "notes_schedule",
            "riser_count": len(model.risers),
            "schedule_row_count": len(model.schedule_entries),
            "reported_total_sections": tot_all_sec,
            "reported_total_groups": tot_all_grp,
        },
    )

    out = Path(output_dxf_path).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    doc.audit()
    doc.saveas(out)
    return {
        "dxf_path": str(out),
        "drawing_no": drawing_no,
        "sheet_bounds_mm": [0.0, 0.0, sheet_w, sheet_h],
        "paper_size_mm": [sheet_w, sheet_h],
        "schedule_rows": len(model.schedule_entries),
    }
