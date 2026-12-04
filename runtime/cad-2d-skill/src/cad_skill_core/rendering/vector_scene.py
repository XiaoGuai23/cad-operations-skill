"""Extract layer-grouped 2D vector geometry, PaperSpace viewports, Xrefs, and ACI colors from DXF."""

from __future__ import annotations

from math import atan2, cos, degrees, hypot, pi, radians, sin
from pathlib import Path
from typing import Any, Callable

import ezdxf
from ezdxf import bbox
from ezdxf.lldxf.tagwriter import TagCollector
from ezdxf.render import hatching

from cad_skill_core.revision.common import _plain, sha256_file, snapshot_modelspace, values_close

# Standard AutoCAD Color Index (ACI 1..9 + common indices) for Dark & Light CAD themes
_ACI_DARK_HEX: dict[int, str] = {
    1: "#ff4d4f",  # Red (Centerlines / Alerts)
    2: "#facc15",  # Yellow (Dimensions)
    3: "#4ade80",  # Green
    4: "#22d3ee",  # Cyan (Hidden lines)
    5: "#60a5fa",  # Blue
    6: "#e879f9",  # Magenta
    7: "#f8fafc",  # White on dark background (Outlines / Text)
    8: "#94a3b8",  # Grey (Hatch / Grid)
    9: "#cbd5e1",  # Light Grey
}

_ACI_LIGHT_HEX: dict[int, str] = {
    1: "#dc2626",
    2: "#b45309",
    3: "#15803d",
    4: "#0e7490",
    5: "#1d4ed8",
    6: "#a21caf",
    7: "#0f172a",  # Crisp black/slate on white paper
    8: "#64748b",
    9: "#94a3b8",
}

_SCENE_PRIMITIVE_LIMIT = 100_000


def _aci_colors(aci: int) -> tuple[str, str]:
    c = abs(int(aci)) if aci else 7
    return _ACI_DARK_HEX.get(c, "#38bdf8"), _ACI_LIGHT_HEX.get(c, "#1e293b")


def _entity_extrusion(ent: Any) -> tuple[float, float, float]:
    """Return normalized DXF extrusion vector (defaults to WCS +Z)."""
    try:
        ext = ent.dxf.get("extrusion", (0.0, 0.0, 1.0))
        ex, ey, ez = float(ext.x), float(ext.y), float(ext.z)
    except Exception:
        try:
            ex, ey, ez = float(ext[0]), float(ext[1]), float(ext[2])
        except Exception:
            return (0.0, 0.0, 1.0)
    mag = (ex * ex + ey * ey + ez * ez) ** 0.5
    if mag <= 1e-12:
        return (0.0, 0.0, 1.0)
    return (ex / mag, ey / mag, ez / mag)


def _ocs_to_wcs_xy(ent: Any, pt: Any) -> tuple[float, float]:
    """Transform an OCS point (Vec3/tuple) to WCS (x, y) honoring entity extrusion."""
    ex, ey, ez = _entity_extrusion(ent)
    if abs(ex) <= 1e-6 and abs(ey) <= 1e-6 and ez > 0.0:
        return float(pt.x), float(pt.y)
    w = ent.ocs().to_wcs(pt)
    return float(w.x), float(w.y)


def _extract_primitive_items(
    ent: Any,
    root_handle: str,
    fallback_layer: str,
    out: list[dict[str, Any]],
    depth: int = 0,
    limit: int = 25_000,
) -> None:
    if depth > 4 or len(out) >= limit:
        return
    dxftype = ent.dxftype()
    layer = str(ent.dxf.get("layer", fallback_layer) or fallback_layer)
    if layer == "0" and fallback_layer != "0":
        layer = fallback_layer

    if dxftype == "LINE":
        s, e = ent.dxf.start, ent.dxf.end
        out.append(
            {
                "k": "seg",
                "h": root_handle,
                "l": layer,
                "d": [round(float(s.x), 3), round(float(s.y), 3), round(float(e.x), 3), round(float(e.y), 3)],
            }
        )
    elif dxftype == "CIRCLE":
        ex, ey, _ez = _entity_extrusion(ent)
        r = float(ent.dxf.radius)
        if abs(ex) <= 1e-6 and abs(ey) <= 1e-6:
            cx, cy = _ocs_to_wcs_xy(ent, ent.dxf.center)
            out.append(
                {
                    "k": "circle",
                    "h": root_handle,
                    "l": layer,
                    "d": [round(cx, 3), round(cy, 3), round(r, 3)],
                }
            )
        else:
            try:
                pts = [
                    [round(float(p.x), 3), round(float(p.y), 3)]
                    for p in ent.flattening(max(r * 0.02, 0.1))
                ]
                if len(pts) >= 3:
                    out.append({"k": "poly", "h": root_handle, "l": layer, "pts": pts, "c": True})
            except Exception:
                cx, cy = _ocs_to_wcs_xy(ent, ent.dxf.center)
                out.append(
                    {
                        "k": "circle",
                        "h": root_handle,
                        "l": layer,
                        "d": [round(cx, 3), round(cy, 3), round(r, 3)],
                    }
                )
    elif dxftype == "ARC":
        ex, ey, ez = _entity_extrusion(ent)
        r = float(ent.dxf.radius)
        sa = float(ent.dxf.start_angle)
        ea = float(ent.dxf.end_angle)
        if abs(ex) <= 1e-6 and abs(ey) <= 1e-6:
            cx, cy = _ocs_to_wcs_xy(ent, ent.dxf.center)
            if ez < 0.0:
                if abs((ea - sa) % 360.0) < 1e-6 and abs(ea - sa) > 1e-6:
                    sa, ea = 0.0, 360.0
                else:
                    sa, ea = (180.0 - ea) % 360.0, (180.0 - sa) % 360.0
            out.append(
                {
                    "k": "arc",
                    "h": root_handle,
                    "l": layer,
                    "d": [round(cx, 3), round(cy, 3), round(r, 3), round(sa, 3), round(ea, 3)],
                }
            )
        else:
            try:
                pts = [
                    [round(float(p.x), 3), round(float(p.y), 3)]
                    for p in ent.flattening(max(r * 0.02, 0.1))
                ]
                if len(pts) >= 2:
                    out.append({"k": "poly", "h": root_handle, "l": layer, "pts": pts, "c": False})
            except Exception:
                cx, cy = _ocs_to_wcs_xy(ent, ent.dxf.center)
                out.append(
                    {
                        "k": "arc",
                        "h": root_handle,
                        "l": layer,
                        "d": [round(cx, 3), round(cy, 3), round(r, 3), round(sa, 3), round(ea, 3)],
                    }
                )
    elif dxftype == "LWPOLYLINE":
        has_bulge = any(abs(pt[4]) > 1e-7 for pt in ent.get_points("xyseb"))
        if has_bulge:
            for sub in ent.virtual_entities():
                _extract_primitive_items(sub, root_handle, layer, out, depth + 1, limit)
        else:
            ex, ey, ez = _entity_extrusion(ent)
            if abs(ex) <= 1e-6 and abs(ey) <= 1e-6 and ez > 0.0:
                pts = [[round(float(x), 3), round(float(y), 3)] for x, y in ent.get_points("xy")]
            else:
                pts = [[round(float(p.x), 3), round(float(p.y), 3)] for p in ent.vertices_in_wcs()]
            if len(pts) >= 2:
                out.append(
                    {
                        "k": "poly",
                        "h": root_handle,
                        "l": layer,
                        "pts": pts,
                        "c": bool(ent.closed),
                    }
                )
    elif dxftype == "POLYLINE":
        for sub in ent.virtual_entities():
            _extract_primitive_items(sub, root_handle, layer, out, depth + 1, limit)
    elif dxftype in {"TEXT", "MTEXT"}:
        align_mode = ""
        if dxftype == "TEXT":
            txt = str(ent.dxf.get("text", ""))
            ins = ent.get_placement()[1] or ent.dxf.insert
            ix, iy = _ocs_to_wcs_xy(ent, ins)
            height = float(ent.dxf.get("height", 3.5))
            rot = float(ent.dxf.get("rotation", 0.0))
            halign = int(ent.dxf.get("halign", 0))
            valign = int(ent.dxf.get("valign", 0))
            if halign in {1, 4} and valign == 2:
                align_mode = "mc"
            elif halign in {1, 4}:
                align_mode = "c"
            elif halign == 0 and valign == 2:
                align_mode = "ml"
            elif halign == 2 and valign == 2:
                align_mode = "mr"
        else:
            txt = ent.plain_text()
            ins = ent.dxf.insert
            ix, iy = float(ins.x), float(ins.y)
            height = float(ent.dxf.get("char_height", 3.5))
            rot = float(ent.dxf.get("rotation", 0.0))
        if txt.strip():
            item_dict: dict[str, Any] = {
                "k": "text",
                "h": root_handle,
                "l": layer,
                "x": round(ix, 3),
                "y": round(iy, 3),
                "s": round(max(height, 1.2), 3),
                "r": round(rot, 2),
                "t": txt,
            }
            if align_mode:
                item_dict["a"] = align_mode
            out.append(item_dict)
    elif dxftype == "INSERT":
        try:
            row_cnt = max(1, int(ent.dxf.get("row_count", 1) or 1))
            col_cnt = max(1, int(ent.dxf.get("column_count", 1) or 1))
            if row_cnt * col_cnt > 1:
                for cell_idx, cell_ins in enumerate(ent.multi_insert()):
                    if len(out) >= limit:
                        break
                    cell_start = len(out)
                    for sub in cell_ins.virtual_entities():
                        _extract_primitive_items(sub, root_handle, layer, out, depth + 1, limit)
                    for prim in out[cell_start:]:
                        if "mc" not in prim:
                            prim["mc"] = cell_idx
                        else:
                            prim["mc"] = f"{cell_idx}:{prim['mc']}"
            else:
                for sub in ent.virtual_entities():
                    _extract_primitive_items(sub, root_handle, layer, out, depth + 1, limit)
        except Exception:
            pass
    elif dxftype in {"DIMENSION", "LEADER", "MULTILEADER", "ACAD_PROXY_ENTITY"}:
        try:
            for sub in ent.virtual_entities():
                _extract_primitive_items(sub, root_handle, layer, out, depth + 1, limit)
        except Exception:
            pass
    elif dxftype == "HATCH":
        try:
            for line_start, line_end in hatching.hatch_entity(ent, jiggle_origin=False):
                if len(out) >= limit:
                    break
                out.append(
                    {
                        "k": "seg",
                        "h": root_handle,
                        "l": layer,
                        "d": [
                            round(float(line_start.x), 3),
                            round(float(line_start.y), 3),
                            round(float(line_end.x), 3),
                            round(float(line_end.y), 3),
                        ],
                    }
                )
        except Exception:
            pass
    elif dxftype == "SOLID":
        pts = []
        for idx in ("vtx0", "vtx1", "vtx3", "vtx2"):
            if ent.dxf.hasattr(idx):
                v = getattr(ent.dxf, idx)
                vx, vy = _ocs_to_wcs_xy(ent, v)
                pts.append([round(vx, 3), round(vy, 3)])
        if len(pts) >= 3:
            out.append({"k": "solid", "h": root_handle, "l": layer, "pts": pts})
    elif dxftype == "SPLINE":
        try:
            fl = ent.flattening(0.5)
            pts = [[round(float(p.x), 3), round(float(p.y), 3)] for p in fl]
            if len(pts) >= 2:
                out.append({"k": "poly", "h": root_handle, "l": layer, "pts": pts, "c": bool(ent.closed)})
        except Exception:
            pass
    elif dxftype == "ELLIPSE":
        try:
            pts = [
                [round(float(p.x), 3), round(float(p.y), 3)]
                for p in ent.vertices(ent.params(36))
            ]
            if len(pts) >= 2:
                out.append({"k": "poly", "h": root_handle, "l": layer, "pts": pts, "c": False})
        except Exception:
            pass


def _describe_root_entity(ent: Any) -> str:
    dt = ent.dxftype()
    if dt == "CIRCLE":
        cx, cy = _ocs_to_wcs_xy(ent, ent.dxf.center)
        r = float(ent.dxf.radius)
        return f"圆孔/圆 ⌀{2.0 * r:.2f} @ ({cx:.1f}, {cy:.1f})"
    if dt == "ARC":
        cx, cy = _ocs_to_wcs_xy(ent, ent.dxf.center)
        r = float(ent.dxf.radius)
        return f"圆弧 R{r:.2f} @ ({cx:.1f}, {cy:.1f})"
    if dt == "LINE":
        s, e = ent.dxf.start, ent.dxf.end
        ln = hypot(float(e.x) - float(s.x), float(e.y) - float(s.y))
        return f"直线 L={ln:.2f}"
    if dt == "LWPOLYLINE":
        pts = list(ent.get_points("xy"))
        return f"{'闭合' if ent.closed else '开放'}多段线 ({len(pts)} 顶点)"
    if dt == "DIMENSION":
        txt = str(ent.dxf.get("text", "")).strip()
        if not txt or txt == "<>":
            try:
                txt = f"{float(ent.get_measurement()):.2f}"
            except Exception:
                txt = "关联标注"
        return f"尺寸标注「{txt}」"
    if dt in {"TEXT", "MTEXT"}:
        txt = str(ent.dxf.get("text", "")).strip() if dt == "TEXT" else ent.plain_text().strip()
        return f"文字「{txt[:22]}」"
    return dt


def _arc_extent_points(cx: float, cy: float, r: float, sa: float, ea: float) -> list[tuple[float, float]]:
    sweep = (ea - sa) % 360.0 or 360.0
    angles = [sa, sa + sweep]
    first_quadrant = (sa // 90.0 + 1.0) * 90.0
    a = first_quadrant
    while a < sa + sweep:
        angles.append(a)
        a += 90.0
    return [(cx + r * cos(ang * pi / 180.0), cy + r * sin(ang * pi / 180.0)) for ang in angles]


def _primitive_bounds(primitives: list[dict[str, Any]]) -> list[float] | None:
    """Extents of the collected (preview) primitives, used when the preview is truncated."""
    xs: list[float] = []
    ys: list[float] = []
    for prim in primitives:
        kind = prim.get("k")
        if kind == "seg":
            x1, y1, x2, y2 = prim["d"]
            xs += [x1, x2]
            ys += [y1, y2]
        elif kind == "circle":
            cx, cy, r = prim["d"]
            xs += [cx - r, cx + r]
            ys += [cy - r, cy + r]
        elif kind == "arc":
            for px, py in _arc_extent_points(*prim["d"]):
                xs.append(px)
                ys.append(py)
        elif kind in {"poly", "solid"}:
            for px, py in prim["pts"]:
                xs.append(px)
                ys.append(py)
        elif kind == "text":
            xs.append(prim["x"])
            ys.append(prim["y"])
    if not xs:
        return None
    return [round(min(xs), 3), round(min(ys), 3), round(max(xs), 3), round(max(ys), 3)]


def depth_guard_ok(host_path: Path, xref_path: Path) -> bool:
    return host_path.resolve() != xref_path.resolve()


def _validate_xref_safety(
    xr_file: Path,
    xref_validator: Callable[[Path], Any] | None = None,
) -> None:
    """Enforce optional caller validator plus 32 MiB size and DXF-bomb safety limits on an XREF file."""
    from cad_skill_core.dxf_safety import DEFAULT_MAX_INPUT_BYTES, inspect_dxf_safety_limits
    from cad_skill_core.path_guard import MCPSandboxError

    if xref_validator is not None:
        xref_validator(xr_file)
    st = xr_file.stat()
    if st.st_size > DEFAULT_MAX_INPUT_BYTES:
        raise MCPSandboxError(f"XREF file exceeds {DEFAULT_MAX_INPUT_BYTES} byte limit: {xr_file.name}")
    inspect_dxf_safety_limits(xr_file)


def _transform_xref_primitive(
    sp: dict[str, Any],
    ix: float,
    iy: float,
    sx: float,
    sy: float,
    rot_deg: float,
) -> dict[str, Any]:
    """Apply full 2D affine INSERT transform (scale -> rotate -> translate) to an XREF primitive."""
    rot_rad = radians(rot_deg)
    ca, sa = cos(rot_rad), sin(rot_rad)

    def _xform_pt(x: float, y: float) -> tuple[float, float]:
        xs, ys = x * sx, y * sy
        return ix + xs * ca - ys * sa, iy + xs * sa + ys * ca

    def _xform_angle_deg(ang_deg: float) -> float:
        a = radians(ang_deg)
        vx, vy = sx * cos(a), sy * sin(a)
        rx = vx * ca - vy * sa
        ry = vx * sa + vy * ca
        return degrees(atan2(ry, rx)) % 360.0

    k = sp["k"]
    if k == "seg":
        x1, y1 = _xform_pt(float(sp["d"][0]), float(sp["d"][1]))
        x2, y2 = _xform_pt(float(sp["d"][2]), float(sp["d"][3]))
        sp["d"] = [round(x1, 3), round(y1, 3), round(x2, 3), round(y2, 3)]
    elif k in {"poly", "solid"}:
        sp["pts"] = [
            [round(px, 3), round(py, 3)]
            for px, py in (_xform_pt(float(pt[0]), float(pt[1])) for pt in sp["pts"])
        ]
    elif k == "circle":
        cx, cy, r = float(sp["d"][0]), float(sp["d"][1]), float(sp["d"][2])
        if abs(abs(sx) - abs(sy)) <= 1e-6:
            ncx, ncy = _xform_pt(cx, cy)
            sp["d"] = [round(ncx, 3), round(ncy, 3), round(r * abs(sx), 3)]
        else:
            steps = 36
            pts = []
            for st in range(steps):
                a = 2.0 * pi * (st / steps)
                px, py = _xform_pt(cx + r * cos(a), cy + r * sin(a))
                pts.append([round(px, 3), round(py, 3)])
            sp.pop("d", None)
            sp["k"] = "poly"
            sp["pts"] = pts
            sp["c"] = True
    elif k == "arc":
        cx, cy, r = float(sp["d"][0]), float(sp["d"][1]), float(sp["d"][2])
        sa_deg, ea_deg = float(sp["d"][3]), float(sp["d"][4])
        if abs(abs(sx) - abs(sy)) <= 1e-6:
            ncx, ncy = _xform_pt(cx, cy)
            is_full = abs((ea_deg - sa_deg) % 360.0) < 1e-6 and abs(ea_deg - sa_deg) > 1e-6
            if is_full:
                nsa, nea = 0.0, 360.0
            else:
                ta_s = _xform_angle_deg(sa_deg)
                ta_e = _xform_angle_deg(ea_deg)
                if sx * sy < 0.0:
                    nsa, nea = ta_e, ta_s
                else:
                    nsa, nea = ta_s, ta_e
            sp["d"] = [round(ncx, 3), round(ncy, 3), round(r * abs(sx), 3), round(nsa, 3), round(nea, 3)]
        else:
            sweep = (ea_deg - sa_deg) % 360.0 or 360.0
            steps = 36
            pts = []
            for st in range(steps + 1):
                a = radians(sa_deg + sweep * (st / steps))
                px, py = _xform_pt(cx + r * cos(a), cy + r * sin(a))
                pts.append([round(px, 3), round(py, 3)])
            sp.pop("d", None)
            sp["k"] = "poly"
            sp["pts"] = pts
            sp["c"] = False
    elif k == "text":
        nx, ny = _xform_pt(float(sp["x"]), float(sp["y"]))
        sp["x"] = round(nx, 3)
        sp["y"] = round(ny, 3)
        sp["s"] = round(max(float(sp.get("s", 3.5)) * abs(sy), 1.2), 3)
        orig_r = float(sp.get("r", 0.0) or 0.0)
        if abs(rot_deg) > 1e-9 or sx < 0.0 or sy < 0.0 or abs(sx - sy) > 1e-6:
            sp["r"] = round(_xform_angle_deg(orig_r), 2)
    return sp


def extract_dxf_vector_scene(
    dxf_path: Path,
    *,
    sha256: str | None = None,
    layout_name: str = "Model",
    allowed_xref_roots: tuple[Path, ...] = (),
    primitive_limit: int = _SCENE_PRIMITIVE_LIMIT,
    xref_validator: Callable[[Path], Any] | None = None,
) -> dict[str, Any]:
    """Read a DXF and return layer metadata, millimetre extents, entity metadata, and interactive vector primitives."""
    from cad_skill_core.revision.dwg_ecosystem import (
        extract_paperspace_viewports,
        inspect_dwg_ecosystem,
        is_dynamic_block_insert,
        is_xref_insert,
        project_modelspace_primitives_through_viewport,
        resolve_safe_xref_dxf_path,
    )

    resolved = Path(dxf_path).resolve(strict=True)
    doc = ezdxf.readfile(resolved)
    msp = doc.modelspace()
    eco_info = inspect_dwg_ecosystem(doc, host_dxf_path=resolved, allowed_xref_roots=allowed_xref_roots)

    layer_defs: dict[str, dict[str, Any]] = {}
    for lyr in doc.layers:
        lname = str(lyr.dxf.name)
        aci = int(lyr.color)
        dark_hex, light_hex = _aci_colors(aci)
        ltype = str(lyr.dxf.get("linetype", "CONTINUOUS")).upper()
        layer_defs[lname] = {
            "name": lname,
            "aci_color": aci,
            "hex_dark": dark_hex,
            "hex_light": light_hex,
            "linetype": ltype,
            "count": 0,
        }

    def _record_layer_usage(items: list[dict[str, Any]]) -> None:
        for item in items:
            ln = item["l"]
            if ln not in layer_defs:
                dh, lh = _aci_colors(8 if ln.startswith("XREF|") else 7)
                layer_defs[ln] = {
                    "name": ln,
                    "aci_color": 8 if ln.startswith("XREF|") else 7,
                    "hex_dark": dh,
                    "hex_light": lh,
                    "linetype": "CONTINUOUS",
                    "count": 0,
                }
            layer_defs[ln]["count"] += 1

    ms_primitives: list[dict[str, Any]] = []
    xref_primitives: list[dict[str, Any]] = []
    xr_doc_cache: dict[Path, ezdxf.document.Drawing | None] = {}
    entities_meta: dict[str, dict[str, Any]] = {}
    preview_truncated = False

    def _build_entity_meta(ent: Any, layer_name: str) -> dict[str, Any]:
        is_proxy = ent.dxftype() == "ACAD_PROXY_ENTITY"
        is_dyn = is_dynamic_block_insert(doc, ent)
        desc = _describe_root_entity(ent)
        if is_proxy:
            desc = "自定义代理实体 (只读预览)"
        elif is_dyn:
            desc = f"动态块实例 ({ent.dxf.get('name', '*U')})"
        meta_entry: dict[str, Any] = {
            "t": ent.dxftype(),
            "l": layer_name,
            "ro": is_proxy,
            "dyn": is_dyn,
            "desc": desc,
        }
        if ent.dxftype() == "DIMENSION":
            meta_entry["dimtype"] = int(ent.dxf.get("dimtype", 0))
        return meta_entry

    for root_ent in msp:
        if root_ent.dxftype() == "MESH":
            continue
        root_handle = str(root_ent.dxf.get("handle", "")).upper()
        root_layer = str(root_ent.dxf.get("layer", "0") or "0")
        is_xr, xr_path = is_xref_insert(doc, root_ent)
        if is_xr:
            xr_file = resolve_safe_xref_dxf_path(xr_path, resolved, allowed_xref_roots)
            if xr_file is not None and depth_guard_ok(resolved, xr_file):
                if xr_file not in xr_doc_cache:
                    _validate_xref_safety(xr_file, xref_validator=xref_validator)
                    try:
                        xr_doc_cache[xr_file] = ezdxf.readfile(xr_file)
                    except Exception:
                        xr_doc_cache[xr_file] = None
                xr_doc = xr_doc_cache[xr_file]
                if xr_doc is not None:
                    ins_pt = root_ent.dxf.insert
                    ix, iy = float(ins_pt.x), float(ins_pt.y)
                    sx = float(root_ent.dxf.get("xscale", 1.0) or 1.0)
                    sy = float(root_ent.dxf.get("yscale", 1.0) or 1.0)
                    rot_deg = float(root_ent.dxf.get("rotation", 0.0) or 0.0)
                    b_len = len(ms_primitives)
                    xr_prefix = f"XREF|{xr_file.stem}"
                    for xe in xr_doc.modelspace():
                        if xe.dxftype() == "MESH":
                            continue
                        remaining = primitive_limit - len(ms_primitives)
                        if remaining <= 0:
                            probe_out: list[dict[str, Any]] = []
                            _extract_primitive_items(
                                xe, root_handle, f"{xr_prefix}|{xe.dxf.get('layer', '0')}", probe_out, limit=1
                            )
                            if probe_out:
                                preview_truncated = True
                                break
                            continue
                        sub_out: list[dict[str, Any]] = []
                        _extract_primitive_items(
                            xe,
                            root_handle,
                            f"{xr_prefix}|{xe.dxf.get('layer', '0')}",
                            sub_out,
                            limit=remaining + 1,
                        )
                        if len(sub_out) > remaining:
                            preview_truncated = True
                            sub_out = sub_out[:remaining]
                        xe_layer = f"{xr_prefix}|{xe.dxf.get('layer', '0')}"
                        for sp in sub_out:
                            sp["l"] = xe_layer
                            _transform_xref_primitive(sp, ix, iy, sx, sy, rot_deg)
                            ms_primitives.append(sp)
                            xref_primitives.append(sp)
                        if preview_truncated:
                            break
                    if len(ms_primitives) > b_len and root_handle:
                        entities_meta[root_handle] = {
                            "t": "XREF",
                            "l": root_layer,
                            "ro": True,
                            "desc": f"外部参照「{xr_file.name}」(只读挂载)",
                        }
                    if preview_truncated:
                        break
            continue

        before_len = len(ms_primitives)
        _extract_primitive_items(root_ent, root_handle, root_layer, ms_primitives, limit=primitive_limit + 1)
        if len(ms_primitives) > primitive_limit:
            preview_truncated = True
            ms_primitives.pop()
        added = len(ms_primitives) - before_len
        if added > 0 and root_handle:
            entities_meta[root_handle] = _build_entity_meta(root_ent, root_layer)

        if preview_truncated:
            break

    target_layout = layout_name if (layout_name in doc.layouts and layout_name != "Model") else "Model"
    if target_layout == "Model":
        primitives = ms_primitives
        _record_layer_usage(primitives)
        truncated_bounds = _primitive_bounds(primitives) if preview_truncated else None
        if truncated_bounds is not None:
            bounds_mm = truncated_bounds
        elif preview_truncated:
            bounds_mm = [0.0, 0.0, 420.0, 297.0]
        else:
            ext = bbox.extents(msp)
            xr_bounds = _primitive_bounds(xref_primitives) if xref_primitives else None
            if ext.has_data and ext.extmax.x > ext.extmin.x - 1e-6:
                bounds_mm = [
                    round(float(ext.extmin.x), 3),
                    round(float(ext.extmin.y), 3),
                    round(float(ext.extmax.x), 3),
                    round(float(ext.extmax.y), 3),
                ]
                if xr_bounds is not None:
                    bounds_mm = [
                        round(min(bounds_mm[0], xr_bounds[0]), 3),
                        round(min(bounds_mm[1], xr_bounds[1]), 3),
                        round(max(bounds_mm[2], xr_bounds[2]), 3),
                        round(max(bounds_mm[3], xr_bounds[3]), 3),
                    ]
            elif xr_bounds is not None:
                bounds_mm = xr_bounds
            else:
                bounds_mm = [0.0, 0.0, 420.0, 297.0]
    else:
        ps_layout = doc.layouts.get(target_layout)
        primitives = []
        for ps_ent in ps_layout:
            if ps_ent.dxftype() in {"VIEWPORT", "MESH"}:
                continue
            ph = str(ps_ent.dxf.get("handle", "")).upper()
            pl = str(ps_ent.dxf.get("layer", "0") or "0")
            before_ps = len(primitives)
            _extract_primitive_items(ps_ent, ph, pl, primitives, limit=primitive_limit + 1)
            if len(primitives) > primitive_limit:
                preview_truncated = True
                primitives.pop()
            if len(primitives) > before_ps and ph:
                entities_meta[ph] = _build_entity_meta(ps_ent, pl)
            if preview_truncated:
                break
        vps = extract_paperspace_viewports(doc, target_layout)
        for vp_info in vps:
            if len(primitives) >= primitive_limit:
                preview_truncated = True
                break
            cx0, cy0, cx1, cy1 = vp_info["paper_clip_box"]
            primitives.append(
                {
                    "k": "poly",
                    "h": vp_info["handle"],
                    "l": "FRAME",
                    "pts": [
                        [round(cx0, 3), round(cy0, 3)],
                        [round(cx1, 3), round(cy0, 3)],
                        [round(cx1, 3), round(cy1, 3)],
                        [round(cx0, 3), round(cy1, 3)],
                    ],
                    "c": True,
                }
            )
            remaining = primitive_limit - len(primitives)
            if remaining <= 0:
                if project_modelspace_primitives_through_viewport(ms_primitives, vp_info, limit=1):
                    preview_truncated = True
                break
            proj = project_modelspace_primitives_through_viewport(ms_primitives, vp_info, limit=remaining + 1)
            if len(proj) > remaining:
                preview_truncated = True
                primitives.extend(proj[:remaining])
                break
            primitives.extend(proj)
        _record_layer_usage(primitives)
        if preview_truncated:
            tb = _primitive_bounds(primitives)
            if tb is not None:
                xs_b = [tb[0], tb[2]] + [v["paper_clip_box"][0] for v in vps] + [v["paper_clip_box"][2] for v in vps]
                ys_b = [tb[1], tb[3]] + [v["paper_clip_box"][1] for v in vps] + [v["paper_clip_box"][3] for v in vps]
                bounds_mm = [round(min(xs_b), 3), round(min(ys_b), 3), round(max(xs_b), 3), round(max(ys_b), 3)]
            elif vps:
                xs_v = [v["paper_clip_box"][0] for v in vps] + [v["paper_clip_box"][2] for v in vps]
                ys_v = [v["paper_clip_box"][1] for v in vps] + [v["paper_clip_box"][3] for v in vps]
                bounds_mm = [
                    round(min(xs_v) - 10.0, 3),
                    round(min(ys_v) - 10.0, 3),
                    round(max(xs_v) + 10.0, 3),
                    round(max(ys_v) + 10.0, 3),
                ]
            else:
                bounds_mm = [0.0, 0.0, 420.0, 297.0]
        else:
            ps_ext = bbox.extents(e for e in ps_layout if e.dxftype() != "VIEWPORT")
            if ps_ext.has_data and ps_ext.extmax.x > ps_ext.extmin.x - 1e-6:
                xs_all = [float(ps_ext.extmin.x), float(ps_ext.extmax.x)]
                ys_all = [float(ps_ext.extmin.y), float(ps_ext.extmax.y)]
                for v in vps:
                    xs_all.extend([v["paper_clip_box"][0], v["paper_clip_box"][2]])
                    ys_all.extend([v["paper_clip_box"][1], v["paper_clip_box"][3]])
                bounds_mm = [
                    round(min(xs_all), 3),
                    round(min(ys_all), 3),
                    round(max(xs_all), 3),
                    round(max(ys_all), 3),
                ]
            elif vps:
                xs_v = [v["paper_clip_box"][0] for v in vps] + [v["paper_clip_box"][2] for v in vps]
                ys_v = [v["paper_clip_box"][1] for v in vps] + [v["paper_clip_box"][3] for v in vps]
                bounds_mm = [
                    round(min(xs_v) - 10.0, 3),
                    round(min(ys_v) - 10.0, 3),
                    round(max(xs_v) + 10.0, 3),
                    round(max(ys_v) + 10.0, 3),
                ]
            else:
                bounds_mm = [0.0, 0.0, 420.0, 297.0]

    used_layers = [info for info in layer_defs.values() if info["count"] > 0]
    used_layers.sort(key=lambda item: (item["name"] == "FRAME", item["name"]))

    return {
        "dxf_name": resolved.name,
        "dxf_path": str(resolved),
        "sha256": sha256 or sha256_file(resolved),
        "units": int(doc.header.get("$INSUNITS", 4)),
        "active_layout": target_layout,
        "layouts": eco_info["layouts"],
        "ecosystem": eco_info,
        "bounds_mm": bounds_mm,
        "layers": used_layers,
        "entity_count": len(entities_meta),
        "entities_meta": entities_meta,
        "primitive_count": len(primitives),
        "preview_truncated": preview_truncated,
        "primitives": primitives,
    }


def _snapshot_block_tree(
    doc: ezdxf.document.Drawing,
    block_name: str,
    cache: dict[str, list[Any]],
    seen: set[str] | None = None,
) -> list[Any]:
    """Recursively snapshot entity tags of a referenced block definition (excluding volatile handles)."""
    if not block_name:
        return []
    key = block_name.casefold()
    if key in cache:
        return cache[key]
    visited = set(seen or ())
    if key in visited or block_name not in doc.blocks:
        return []
    visited.add(key)
    blk = doc.blocks.get(block_name)
    if blk is None:
        return []
    items: list[Any] = []
    for child in blk:
        if not child.is_alive:
            continue
        tags = [
            [tag.code, _plain(tag.value)]
            for tag in TagCollector.dxftags(child)
            if tag.code not in {5, 330}
        ]
        nested: list[Any] = []
        if child.dxftype() == "INSERT":
            nested = _snapshot_block_tree(doc, str(child.dxf.get("name", "")), cache, visited)
        elif child.dxftype() == "DIMENSION":
            nested = _snapshot_block_tree(doc, str(child.dxf.get("geometry", "")), cache, visited)
        items.append([child.dxftype(), tags, nested])
    cache[key] = items
    return items


def _referenced_block_signature(
    doc: ezdxf.document.Drawing,
    ent: Any,
    cache: dict[str, list[Any]],
) -> list[Any]:
    dt = ent.dxftype()
    if dt == "INSERT":
        return _snapshot_block_tree(doc, str(ent.dxf.get("name", "")), cache)
    if dt == "DIMENSION":
        return _snapshot_block_tree(doc, str(ent.dxf.get("geometry", "")), cache)
    return []


def compute_dxf_vector_diff(
    before_dxf_path: Path | str,
    after_dxf_path: Path | str,
    *,
    tolerance: float = 1e-4,
) -> dict[str, Any]:
    """Compute handle-level & vector-primitive red/green overlay diff between two DXF files (including referenced block edits)."""
    before_resolved = Path(before_dxf_path).expanduser().resolve(strict=True)
    after_resolved = Path(after_dxf_path).expanduser().resolve(strict=True)

    before_doc = ezdxf.readfile(before_resolved)
    after_doc = ezdxf.readfile(after_resolved)

    before_snap = {k.upper(): v for k, v in snapshot_modelspace(before_doc).items()}
    after_snap = {k.upper(): v for k, v in snapshot_modelspace(after_doc).items()}

    before_ents = {str(e.dxf.handle).upper(): e for e in before_doc.modelspace() if e.is_alive}
    after_ents = {str(e.dxf.handle).upper(): e for e in after_doc.modelspace() if e.is_alive}

    before_blk_cache: dict[str, list[Any]] = {}
    after_blk_cache: dict[str, list[Any]] = {}

    added_handles = sorted(h for h in after_snap if h not in before_snap)
    deleted_handles = sorted(h for h in before_snap if h not in after_snap)
    modified_handles = sorted(
        h
        for h in (before_snap.keys() & after_snap.keys())
        if (
            not values_close(before_snap[h], after_snap[h], tolerance)
            or not values_close(
                _referenced_block_signature(before_doc, before_ents[h], before_blk_cache),
                _referenced_block_signature(after_doc, after_ents[h], after_blk_cache),
                tolerance,
            )
        )
    )
    untouched_count = len(before_snap.keys() & after_snap.keys()) - len(modified_handles)

    ghost_before_primitives: list[dict[str, Any]] = []
    for h in (*deleted_handles, *modified_handles):
        ent = before_ents.get(h)
        if ent is None or ent.dxftype() == "MESH":
            continue
        _extract_primitive_items(ent, h, str(ent.dxf.get("layer", "0") or "0"), ghost_before_primitives)

    change_items: list[dict[str, Any]] = []
    for h in modified_handles:
        b_ent, a_ent = before_ents.get(h), after_ents.get(h)
        change_items.append(
            {
                "handle": h,
                "status": "modified",
                "dxftype": a_ent.dxftype() if a_ent is not None else (b_ent.dxftype() if b_ent is not None else ""),
                "layer": str(a_ent.dxf.get("layer", "0")) if a_ent is not None else "0",
                "before_desc": _describe_root_entity(b_ent) if b_ent is not None else "",
                "after_desc": _describe_root_entity(a_ent) if a_ent is not None else "",
            }
        )
    for h in added_handles:
        a_ent = after_ents.get(h)
        change_items.append(
            {
                "handle": h,
                "status": "added",
                "dxftype": a_ent.dxftype() if a_ent is not None else "",
                "layer": str(a_ent.dxf.get("layer", "0")) if a_ent is not None else "0",
                "before_desc": "",
                "after_desc": _describe_root_entity(a_ent) if a_ent is not None else "",
            }
        )
    for h in deleted_handles:
        b_ent = before_ents.get(h)
        change_items.append(
            {
                "handle": h,
                "status": "deleted",
                "dxftype": b_ent.dxftype() if b_ent is not None else "",
                "layer": str(b_ent.dxf.get("layer", "0")) if b_ent is not None else "0",
                "before_desc": _describe_root_entity(b_ent) if b_ent is not None else "",
                "after_desc": "",
            }
        )

    return {
        "before_dxf": str(before_resolved),
        "after_dxf": str(after_resolved),
        "before_sha256": sha256_file(before_resolved),
        "after_sha256": sha256_file(after_resolved),
        "summary": {
            "added": len(added_handles),
            "deleted": len(deleted_handles),
            "modified": len(modified_handles),
            "untouched": untouched_count,
            "total_changed": len(added_handles) + len(deleted_handles) + len(modified_handles),
        },
        "added_handles": added_handles,
        "deleted_handles": deleted_handles,
        "modified_handles": modified_handles,
        "ghost_before_primitives": ghost_before_primitives,
        "changes": change_items,
    }
