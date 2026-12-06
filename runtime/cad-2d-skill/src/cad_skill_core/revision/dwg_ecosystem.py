"""Deep DWG/DXF Ecosystem Support: Dynamic Blocks, PaperSpace Multi-Viewports, Xref Mount & Proxy Guards.

Provides real-world design-institute drawing capabilities:
1. Dynamic Block (`*U...` anonymous representation blocks & `AcDbBlockRepresentation` / `ACAD_ENHANCEDBLOCK`
   extension dictionaries) detection and safe single-instance surgical materialization without corrupting
   shared definitions or failing extension-dict checks.
2. External Reference (`Xref` / `is_xref_overlay`) path resolution within sandboxed workspace roots,
   read-only scene mounting, and fail-closed mutation protection.
3. Custom Proxy Entity (`ACAD_PROXY_ENTITY`, e.g. TArch 天正 / 鸿业 walls & symbols) embedded proxy-graphic
   read-only rendering and fail-closed mutation protection.
4. PaperSpace Multi-Viewport (`VIEWPORT`) enumeration, ModelSpace-to-PaperSpace coordinate & clip-window
   projection, and layout integrity snapshotting.
"""

from __future__ import annotations

from math import cos, pi, radians, sin
from pathlib import Path
import re
from typing import Any, Callable, Sequence

import ezdxf

from .common import RevisionError

_DYN_BLOCK_NAME_RE = re.compile(r"^\*U\d+$", re.IGNORECASE)
_DYN_EXT_DICT_KEYS = {
    "ACAD_ENHANCEDBLOCK",
    "ACAD_EVALUATION_GRAPH",
    "ACDBBLOCKREPRESENTATION",
    "AcDbBlockRepresentation",
    "AcDbEvalGraph",
}


def is_dynamic_block_insert(doc: ezdxf.document.Drawing, entity: Any) -> bool:
    """Return True if `entity` is an evaluated or representation-tagged AutoCAD Dynamic Block `INSERT`."""
    if entity.dxftype() != "INSERT":
        return False
    bname = str(entity.dxf.get("name", ""))
    if _DYN_BLOCK_NAME_RE.match(bname):
        return True
    if getattr(entity, "has_extension_dict", False):
        try:
            xdict = entity.get_extension_dict()
            if any(str(k) in _DYN_EXT_DICT_KEYS or "BLOCKREP" in str(k).upper() for k in xdict.keys()):
                return True
        except Exception:
            pass
    blk = doc.blocks.get(bname) if bname in doc.blocks else None
    if blk is not None and getattr(blk.block_record, "has_extension_dict", False):
        try:
            bx = blk.block_record.get_extension_dict()
            if any(str(k) in _DYN_EXT_DICT_KEYS or "ENHANCEDBLOCK" in str(k).upper() for k in bx.keys()):
                return True
        except Exception:
            pass
    return False


def _block_is_or_contains_xref(
    doc: ezdxf.document.Drawing,
    block_name: str,
    seen: set[str],
) -> tuple[bool, str | None]:
    if not block_name or block_name not in doc.blocks:
        return False, None
    key = block_name.casefold()
    if key in seen:
        return False, None
    seen.add(key)
    blk = doc.blocks.get(block_name)
    if blk is None:
        return False, None
    blk_rec = getattr(blk, "block", None)
    if blk_rec is not None and bool(
        blk_rec.is_xref or blk_rec.is_xref_overlay or (int(blk_rec.dxf.get("flags", 0) or 0) & 12)
    ):
        xpath = str(blk_rec.dxf.get("xref_path", "") or "").strip()
        return True, xpath or None
    for child in blk:
        if not getattr(child, "is_alive", True):
            continue
        if child.dxftype() == "INSERT":
            child_name = str(child.dxf.get("name", ""))
            is_xr, xr_path = _block_is_or_contains_xref(doc, child_name, seen)
            if is_xr:
                return True, xr_path
    return False, None


def is_xref_insert(doc: ezdxf.document.Drawing, entity: Any) -> tuple[bool, str | None]:
    """Return `(is_xref, xref_path)` if `entity` is an external-reference `INSERT` (including nested blocks)."""
    if entity.dxftype() != "INSERT":
        return False, None
    bname = str(entity.dxf.get("name", ""))
    return _block_is_or_contains_xref(doc, bname, set())


def resolve_safe_xref_dxf_path(
    raw_xref_path: str | None,
    host_dxf_path: Path,
    allowed_roots: Sequence[Path] = (),
) -> Path | None:
    """Resolve an Xref `.dxf` path strictly inside `host_dxf_path.parent` or `allowed_roots`."""
    if not raw_xref_path or "\x00" in raw_xref_path:
        return None
    normalized = raw_xref_path.replace("\\", "/").strip()
    if not normalized or "\x00" in normalized:
        return None
    cand_rel = Path(normalized)
    roots: list[Path] = []
    for raw_root in (host_dxf_path.parent, *allowed_roots):
        try:
            roots.append(Path(raw_root).resolve())
        except (OSError, ValueError):
            continue
    if not roots:
        return None

    raw_candidates: list[Path] = []
    if not cand_rel.is_absolute():
        raw_candidates.append(host_dxf_path.parent / cand_rel)
        if cand_rel.suffix.lower() == ".dwg":
            raw_candidates.append(host_dxf_path.parent / cand_rel.with_suffix(".dxf"))
    else:
        raw_candidates.append(cand_rel)
        if cand_rel.suffix.lower() == ".dwg":
            raw_candidates.append(cand_rel.with_suffix(".dxf"))
    # Also try basename next to host DXF (standard design-institute eTransmit flat bundle layout)
    base_name = cand_rel.name
    if base_name:
        raw_candidates.append(host_dxf_path.parent / base_name)
        if cand_rel.suffix.lower() == ".dwg":
            raw_candidates.append(host_dxf_path.parent / f"{cand_rel.stem}.dxf")

    for raw_cand in raw_candidates:
        try:
            cand = raw_cand.resolve()
            if not cand.is_file() or cand.suffix.lower() != ".dxf":
                continue
        except (OSError, ValueError):
            continue
        for root in roots:
            try:
                cand.relative_to(root)
                return cand
            except ValueError:
                continue
    return None


def guard_protected_ecosystem_handles(
    doc: ezdxf.document.Drawing,
    handles: Sequence[str],
) -> None:
    """Fail closed if any targeted handle belongs to a read-only Xref `INSERT` or `ACAD_PROXY_ENTITY`."""
    edb = doc.entitydb
    for raw_h in handles:
        hu = str(raw_h).upper()
        if hu not in edb:
            continue
        ent = edb[hu]
        is_xr, xr_path = is_xref_insert(doc, ent)
        if is_xr:
            raise RevisionError(
                f"外部参照 (XREF: {xr_path or ent.dxf.get('name', '')}) 图元 #{hu} 处于只读挂载保护状态，禁止直接修改。"
            )
        if ent.dxftype() == "ACAD_PROXY_ENTITY":
            raise RevisionError(
                f"自定义代理实体 (ACAD_PROXY_ENTITY) #{hu} 处于只读保护状态，为防止破坏专有二进制流禁止直接修改。"
            )


def materialize_dynamic_block_insert(
    doc: ezdxf.document.Drawing,
    insert_handle: str,
) -> list[str]:
    """Surgically explode a single dynamic block `INSERT` into clean standalone ModelSpace primitives.

    Strips residual `AcDbBlockRepresentation` extension dictionaries on the materialized children while
    leaving all other dynamic/static block instances untouched.
    """
    hu = str(insert_handle).upper()
    if hu not in doc.entitydb:
        raise RevisionError(f"未找到动态块句柄 #{hu}")
    ent = doc.entitydb[hu]
    if ent.dxftype() != "INSERT":
        raise RevisionError(f"图元 #{hu} 不是块参照 (INSERT)")
    is_xr, _ = is_xref_insert(doc, ent)
    if is_xr:
        raise RevisionError(f"外部参照 #{hu} 禁止拆解")

    exploded = ent.explode()
    new_handles: list[str] = []
    for child in exploded:
        # Strip stale dynamic-block evaluation tags from materialized geometry
        if getattr(child, "has_extension_dict", False):
            try:
                child.discard_extension_dict()
            except Exception:
                pass
        new_handles.append(str(child.dxf.handle).upper())
    return new_handles


def extract_paperspace_viewports(doc: ezdxf.document.Drawing, layout_name: Any) -> list[dict[str, Any]]:
    """Extract active PaperSpace `VIEWPORT` definitions (`id != 1`, `status > 0`) with ModelSpace-to-PaperSpace transforms."""
    if not isinstance(layout_name, str):
        layout_name = str(getattr(layout_name, "name", "") or "")
    if not layout_name or layout_name not in doc.layouts or layout_name == "Model":
        return []
    layout = doc.layouts.get(layout_name)
    out: list[dict[str, Any]] = []
    for vp in layout.query("VIEWPORT"):
        vp_id = int(vp.dxf.get("id", 0) or 0)
        if vp_id == 1:
            # Viewport #1 is the overall PaperSpace camera itself, not a ModelSpace window
            continue
        vp_status = int(vp.dxf.get("status", 0) or 0)
        if vp_status <= 0:
            # Disabled / turned-off viewport (`status == 0` or negative off-screen status)
            continue
        vp_flags = int(vp.dxf.get("flags", 0) or 0)
        if vp_flags & 0x20000:
            # AutoCAD VSF_OFF (bit 0x20000): viewport turned off even if status > 0
            continue
        pw = float(vp.dxf.get("width", 0.0) or 0.0)
        ph = float(vp.dxf.get("height", 0.0) or 0.0)
        vh = float(vp.dxf.get("view_height", 0.0) or 0.0)
        if pw <= 1e-6 or ph <= 1e-6 or vh <= 1e-6:
            continue
        p_center = vp.dxf.center
        pcx, pcy = float(p_center.x), float(p_center.y)
        v_center = vp.dxf.get("view_center_point", (0.0, 0.0))
        v_target = vp.dxf.get("view_target_point", (0.0, 0.0, 0.0))
        vcx, vcy = float(v_center[0]), float(v_center[1])
        vtx, vty = float(v_target[0]), float(v_target[1])
        twist_deg = float(vp.dxf.get("view_twist_angle", 0.0) or 0.0)
        # ModelSpace point that maps onto `paper_center` (backward-compat `model_center` key)
        if abs(twist_deg) > 1e-9:
            ang_inv = radians(-twist_deg)
            ca_i, sa_i = cos(ang_inv), sin(ang_inv)
            mcx = vtx + (vcx * ca_i - vcy * sa_i)
            mcy = vty + (vcx * sa_i + vcy * ca_i)
        else:
            mcx = vtx + vcx
            mcy = vty + vcy
        scale = ph / vh
        mw = pw / scale
        half_mw = 0.5 * mw
        half_mh = 0.5 * vh
        cam_corners = (
            (vcx - half_mw, vcy - half_mh),
            (vcx + half_mw, vcy - half_mh),
            (vcx + half_mw, vcy + half_mh),
            (vcx - half_mw, vcy + half_mh),
        )
        if abs(twist_deg) > 1e-9:
            ang_inv = radians(-twist_deg)
            ca_i, sa_i = cos(ang_inv), sin(ang_inv)
            ms_corners = [
                (
                    round(vtx + cx_c * ca_i - cy_c * sa_i, 4),
                    round(vty + cx_c * sa_i + cy_c * ca_i, 4),
                )
                for cx_c, cy_c in cam_corners
            ]
        else:
            ms_corners = [
                (round(vtx + cx_c, 4), round(vty + cy_c, 4))
                for cx_c, cy_c in cam_corners
            ]
        mc_xs = [pt[0] for pt in ms_corners]
        mc_ys = [pt[1] for pt in ms_corners]
        ang_fwd = radians(twist_deg)
        ca_f, sa_f = cos(ang_fwd), sin(ang_fwd)
        # 2x3 affine matrix mapping ModelSpace (mx, my) -> PaperSpace (px, py):
        # px = m00 * mx + m01 * my + m02; py = m10 * mx + m11 * my + m12
        m00 = scale * ca_f
        m01 = -scale * sa_f
        m02 = pcx - scale * ((vtx * ca_f - vty * sa_f) + vcx)
        m10 = scale * sa_f
        m11 = scale * ca_f
        m12 = pcy - scale * ((vtx * sa_f + vty * ca_f) + vcy)
        vp_layer = str(vp.dxf.get("layer", "0") or "0")
        vp_frozen = [str(fl) for fl in getattr(vp, "frozen_layers", ()) if str(fl)]
        out.append(
            {
                "handle": str(vp.dxf.handle).upper(),
                "viewport_id": vp_id,
                "status": vp_status,
                "layer": vp_layer,
                "frozen_layers": vp_frozen,
                "paper_center": (pcx, pcy),
                "paper_size": (pw, ph),
                "paper_clip_box": (pcx - 0.5 * pw, pcy - 0.5 * ph, pcx + 0.5 * pw, pcy + 0.5 * ph),
                "view_target": (vtx, vty),
                "view_center": (vcx, vcy),
                "model_center": (mcx, mcy),
                "model_size": (mw, vh),
                "model_crop_box": (min(mc_xs), min(mc_ys), max(mc_xs), max(mc_ys)),
                "model_crop_polygon": ms_corners,
                "transform_matrix": (
                    (round(m00, 8), round(m01, 8), round(m02, 4)),
                    (round(m10, 8), round(m11, 8), round(m12, 4)),
                ),
                "scale": scale,
                "twist_deg": twist_deg,
                "view_twist_angle": twist_deg,
                "view_twist_deg": twist_deg,
            }
        )
    return out


def _map_pt_to_paper(mx: float, my: float, vp_info: dict[str, Any]) -> tuple[float, float]:
    pcx, pcy = vp_info["paper_center"]
    sc = float(vp_info["scale"])
    tw = float(vp_info.get("twist_deg", 0.0))
    if "view_target" in vp_info or "view_center" in vp_info:
        vtx, vty = vp_info.get("view_target", (0.0, 0.0))
        vcx, vcy = vp_info.get("view_center", (0.0, 0.0))
        dx, dy = mx - float(vtx), my - float(vty)
        if abs(tw) > 1e-9:
            ang = radians(tw)
            ca, sa = cos(ang), sin(ang)
            dx, dy = dx * ca - dy * sa, dx * sa + dy * ca
        dx -= float(vcx)
        dy -= float(vcy)
        return pcx + dx * sc, pcy + dy * sc
    mcx, mcy = vp_info["model_center"]
    dx, dy = mx - float(mcx), my - float(mcy)
    if abs(tw) > 1e-9:
        ang = radians(tw)
        ca, sa = cos(ang), sin(ang)
        dx, dy = dx * ca - dy * sa, dx * sa + dy * ca
    return pcx + dx * sc, pcy + dy * sc


def _liang_barsky_clip(
    x0: float, y0: float, x1: float, y1: float, clip_box: tuple[float, float, float, float]
) -> tuple[float, float, float, float] | None:
    xmin, ymin, xmax, ymax = clip_box
    dx, dy = x1 - x0, y1 - y0
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, x0 - xmin), (dx, xmax - x0), (-dy, y0 - ymin), (dy, ymax - y0)):
        if abs(p) <= 1e-12:
            if q < -1e-9:
                return None
        else:
            r = q / p
            if p < 0.0:
                if r > t1:
                    return None
                if r > t0:
                    t0 = r
            else:
                if r < t0:
                    return None
                if r < t1:
                    t1 = r
    if t0 > t1:
        return None
    return (x0 + t0 * dx, y0 + t0 * dy, x0 + t1 * dx, y0 + t1 * dy)


def _sutherland_hodgman_clip(
    poly: Sequence[tuple[float, float]],
    clip_box: tuple[float, float, float, float],
) -> list[tuple[float, float]]:
    """Clip a 2D polygon against an axis-aligned rectangle using Sutherland-Hodgman."""
    if len(poly) < 3:
        return []
    xmin, ymin, xmax, ymax = clip_box
    pts = list(poly)

    def _clip_edge(
        subject: list[tuple[float, float]],
        inside: Callable[[tuple[float, float]], bool],
        intersect: Callable[[tuple[float, float], tuple[float, float]], tuple[float, float]],
    ) -> list[tuple[float, float]]:
        if not subject:
            return []
        out: list[tuple[float, float]] = []
        prev = subject[-1]
        prev_in = inside(prev)
        for curr in subject:
            curr_in = inside(curr)
            if curr_in:
                if not prev_in:
                    out.append(intersect(prev, curr))
                out.append(curr)
            elif prev_in:
                out.append(intersect(prev, curr))
            prev = curr
            prev_in = curr_in
        return out

    def _ix_x(x_edge: float) -> Callable[[tuple[float, float], tuple[float, float]], tuple[float, float]]:
        def _fn(a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
            dx = b[0] - a[0]
            if abs(dx) <= 1e-12:
                return (x_edge, a[1])
            t = (x_edge - a[0]) / dx
            return (x_edge, a[1] + t * (b[1] - a[1]))

        return _fn

    def _ix_y(y_edge: float) -> Callable[[tuple[float, float], tuple[float, float]], tuple[float, float]]:
        def _fn(a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
            dy = b[1] - a[1]
            if abs(dy) <= 1e-12:
                return (a[0], y_edge)
            t = (y_edge - a[1]) / dy
            return (a[0] + t * (b[0] - a[0]), y_edge)

        return _fn

    pts = _clip_edge(pts, lambda p: p[0] >= xmin, _ix_x(xmin))
    pts = _clip_edge(pts, lambda p: p[0] <= xmax, _ix_x(xmax))
    pts = _clip_edge(pts, lambda p: p[1] >= ymin, _ix_y(ymin))
    pts = _clip_edge(pts, lambda p: p[1] <= ymax, _ix_y(ymax))

    dedup: list[tuple[float, float]] = []
    for pt in pts:
        if not dedup or abs(pt[0] - dedup[-1][0]) > 1e-9 or abs(pt[1] - dedup[-1][1]) > 1e-9:
            dedup.append(pt)
    if len(dedup) >= 2 and abs(dedup[0][0] - dedup[-1][0]) <= 1e-9 and abs(dedup[0][1] - dedup[-1][1]) <= 1e-9:
        dedup.pop()
    if len(dedup) < 3:
        return []
    area2 = abs(
        sum(
            dedup[i][0] * dedup[(i + 1) % len(dedup)][1] - dedup[(i + 1) % len(dedup)][0] * dedup[i][1]
            for i in range(len(dedup))
        )
    )
    if area2 <= 1e-9:
        return []
    return dedup


def project_modelspace_primitives_through_viewport(
    ms_primitives: Sequence[dict[str, Any]],
    vp_info: dict[str, Any],
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Transform and rectangularly clip ModelSpace Studio primitives into a PaperSpace `VIEWPORT`."""
    clip = vp_info["paper_clip_box"]
    xmin, ymin, xmax, ymax = clip
    sc = float(vp_info["scale"])
    tw = float(vp_info.get("twist_deg", 0.0) or 0.0)
    vp_handle = vp_info["handle"]
    projected: list[dict[str, Any]] = []

    def _emit_seg(prim: dict[str, Any], clipped: tuple[float, float, float, float]) -> None:
        item: dict[str, Any] = {
            "k": "seg",
            "h": prim["h"],
            "l": prim["l"],
            "d": [round(v, 3) for v in clipped],
            "vp": vp_handle,
        }
        if "mc" in prim:
            item["mc"] = prim["mc"]
        if "lw" in prim:
            item["lw"] = prim["lw"]
        if "aci" in prim:
            item["aci"] = prim["aci"]
        projected.append(item)

    for prim in ms_primitives:
        if limit is not None and len(projected) >= limit:
            break
        k = prim["k"]
        if k == "seg":
            x1, y1, x2, y2 = prim["d"]
            px1, py1 = _map_pt_to_paper(x1, y1, vp_info)
            px2, py2 = _map_pt_to_paper(x2, y2, vp_info)
            clipped = _liang_barsky_clip(px1, py1, px2, py2, clip)
            if clipped is not None:
                projected.append({**prim, "d": [round(v, 3) for v in clipped], "vp": vp_handle})
        elif k == "poly":
            pts = [_map_pt_to_paper(pt[0], pt[1], vp_info) for pt in prim["pts"]]
            pairs = list(zip(pts, pts[1:])) + ([(pts[-1], pts[0])] if prim.get("c") and len(pts) >= 3 else [])
            for (ax, ay), (bx, by) in pairs:
                if limit is not None and len(projected) >= limit:
                    break
                clipped = _liang_barsky_clip(ax, ay, bx, by, clip)
                if clipped is not None:
                    _emit_seg(prim, clipped)
        elif k == "solid":
            pts = [_map_pt_to_paper(pt[0], pt[1], vp_info) for pt in prim["pts"]]
            clipped_poly = _sutherland_hodgman_clip(pts, clip)
            if clipped_poly:
                projected.append(
                    {
                        **prim,
                        "pts": [[round(px, 3), round(py, 3)] for px, py in clipped_poly],
                        "vp": vp_handle,
                    }
                )
        elif k in {"circle", "arc"}:
            cx, cy, r = prim["d"][0], prim["d"][1], prim["d"][2]
            pcx, pcy = _map_pt_to_paper(cx, cy, vp_info)
            pr = r * sc
            if pcx + pr < xmin or pcx - pr > xmax or pcy + pr < ymin or pcy - pr > ymax:
                continue
            if pcx - pr >= xmin and pcx + pr <= xmax and pcy - pr >= ymin and pcy + pr <= ymax:
                if k == "circle":
                    projected.append({**prim, "d": [round(pcx, 3), round(pcy, 3), round(pr, 3)], "vp": vp_handle})
                else:
                    sa_deg = float(prim["d"][3])
                    ea_deg = float(prim["d"][4])
                    is_full_arc = abs((ea_deg - sa_deg) % 360.0) < 1e-6 and abs(ea_deg - sa_deg) > 1e-6
                    if is_full_arc:
                        sa_out, ea_out = 0.0, 360.0
                    elif abs(tw) > 1e-9:
                        sa_out = (sa_deg + tw) % 360.0
                        ea_out = (ea_deg + tw) % 360.0
                    else:
                        sa_out, ea_out = sa_deg, ea_deg
                    projected.append(
                        {
                            **prim,
                            "d": [round(pcx, 3), round(pcy, 3), round(pr, 3), round(sa_out, 3), round(ea_out, 3)],
                            "vp": vp_handle,
                        }
                    )
            else:
                # Clip circle/arc crossing viewport boundary via chord discretization
                if k == "arc":
                    sa_deg_raw = float(prim["d"][3])
                    ea_deg_raw = float(prim["d"][4])
                    sweep_deg = (ea_deg_raw - sa_deg_raw) % 360.0
                    if sweep_deg <= 1e-6 and abs(ea_deg_raw - sa_deg_raw) > 1e-6:
                        sweep_deg = 360.0
                    sa = radians((sa_deg_raw + tw) % 360.0)
                    ea = sa + radians(sweep_deg)
                else:
                    sa = 0.0
                    ea = 2.0 * pi
                steps = 32
                prev_pt = (pcx + pr * cos(sa), pcy + pr * sin(sa))
                for st in range(1, steps + 1):
                    if limit is not None and len(projected) >= limit:
                        break
                    ang = sa + (ea - sa) * (st / steps)
                    cur_pt = (pcx + pr * cos(ang), pcy + pr * sin(ang))
                    clipped = _liang_barsky_clip(prev_pt[0], prev_pt[1], cur_pt[0], cur_pt[1], clip)
                    if clipped is not None:
                        _emit_seg(prim, clipped)
                    prev_pt = cur_pt
        elif k == "text":
            px, py = _map_pt_to_paper(prim["x"], prim["y"], vp_info)
            orig_r = float(prim.get("r", 0.0) or 0.0)
            new_r_val = (orig_r + tw) % 360.0 if abs(tw) > 1e-9 else orig_r
            ps_h = max(float(prim.get("s", 3.5)) * sc, 0.05)
            lines = str(prim.get("t", "") or "").splitlines() or [""]
            max_line_w = max(
                (
                    sum(0.96 if ord(ch) > 0x02FF else 0.60 for ch in ln) * ps_h
                    for ln in lines
                ),
                default=ps_h,
            )
            block_w = max(max_line_w, ps_h * 0.6)
            block_h = ps_h + max(0, len(lines) - 1) * ps_h * 1.25
            align = str(prim.get("a", "") or "").lower()
            if align in {"r", "tr", "mr", "br"}:
                lx0, lx1 = -block_w, 0.0
            elif align in {"c", "tc", "mc", "bc"}:
                lx0, lx1 = -0.5 * block_w, 0.5 * block_w
            else:
                lx0, lx1 = 0.0, block_w
            if align in {"tl", "tc", "tr"}:
                ly0, ly1 = -block_h, 0.0
            elif align in {"ml", "mc", "mr"}:
                ly0, ly1 = -0.5 * block_h, 0.5 * block_h
            else:
                ly0, ly1 = 0.0, block_h
            rad_t = radians(new_r_val)
            ct, st_sin = cos(rad_t), sin(rad_t)
            t_corners = [
                (px + lx * ct - ly * st_sin, py + lx * st_sin + ly * ct)
                for lx in (lx0, lx1)
                for ly in (ly0, ly1)
            ]
            tx0 = min(c[0] for c in t_corners)
            tx1 = max(c[0] for c in t_corners)
            ty0 = min(c[1] for c in t_corners)
            ty1 = max(c[1] for c in t_corners)
            if tx1 >= xmin and tx0 <= xmax and ty1 >= ymin and ty0 <= ymax:
                new_r = round(new_r_val, 2) if abs(tw) > 1e-9 else prim.get("r", 0.0)
                projected.append(
                    {
                        **prim,
                        "x": round(px, 3),
                        "y": round(py, 3),
                        "s": round(ps_h, 4) if ps_h < 1.0 else round(ps_h, 3),
                        "r": new_r,
                        "vp": vp_handle,
                    }
                )
    return projected


def inspect_dwg_ecosystem(
    doc: ezdxf.document.Drawing,
    *,
    host_dxf_path: Path | None = None,
    allowed_xref_roots: Sequence[Path] = (),
) -> dict[str, Any]:
    """Summarize dynamic blocks, external references, proxy entities, and PaperSpace multi-viewports."""
    msp = doc.modelspace()
    dyn_handles: list[str] = []
    xref_items: list[dict[str, Any]] = []
    proxy_handles: list[str] = []

    for ent in msp:
        h = str(ent.dxf.get("handle", "")).upper()
        if ent.dxftype() == "ACAD_PROXY_ENTITY":
            proxy_handles.append(h)
            continue
        is_xr, xr_path = is_xref_insert(doc, ent)
        if is_xr:
            resolved_xr = (
                resolve_safe_xref_dxf_path(xr_path, host_dxf_path, allowed_xref_roots)
                if host_dxf_path is not None
                else None
            )
            xref_items.append(
                {
                    "handle": h,
                    "block_name": str(ent.dxf.get("name", "")),
                    "xref_path": xr_path,
                    "resolved_dxf_path": str(resolved_xr) if resolved_xr else None,
                    "mounted": resolved_xr is not None,
                    "read_only": True,
                }
            )
        elif is_dynamic_block_insert(doc, ent):
            dyn_handles.append(h)

    layouts_summary: list[dict[str, Any]] = [{"name": "Model", "kind": "model", "viewport_count": 0}]
    for layout in doc.layouts:
        if layout.name == "Model":
            continue
        vps = extract_paperspace_viewports(doc, layout.name)
        layouts_summary.append(
            {
                "name": layout.name,
                "kind": "paperspace",
                "viewport_count": len(vps),
                "viewports": vps,
            }
        )

    return {
        "dynamic_block_handles": dyn_handles,
        "dynamic_block_count": len(dyn_handles),
        "xref_inserts": xref_items,
        "xref_count": len(xref_items),
        "proxy_entity_handles": proxy_handles,
        "proxy_entity_count": len(proxy_handles),
        "layouts": layouts_summary,
    }
