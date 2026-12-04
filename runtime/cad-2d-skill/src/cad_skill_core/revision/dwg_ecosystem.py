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

from math import cos, radians, sin
from pathlib import Path
import re
from typing import Any, Sequence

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


def is_xref_insert(doc: ezdxf.document.Drawing, entity: Any) -> tuple[bool, str | None]:
    """Return `(is_xref, xref_path)` if `entity` is an external-reference `INSERT`."""
    if entity.dxftype() != "INSERT":
        return False, None
    bname = str(entity.dxf.get("name", ""))
    if bname not in doc.blocks:
        return False, None
    blk = doc.blocks.get(bname)
    blk_rec = getattr(blk, "block", None)
    if blk_rec is not None and bool(blk_rec.is_xref or blk_rec.is_xref_overlay or (int(blk_rec.dxf.get("flags", 0) or 0) & 12)):
        xpath = str(blk_rec.dxf.get("xref_path", "") or "").strip()
        return True, xpath or None
    return False, None


def resolve_safe_xref_dxf_path(
    raw_xref_path: str | None,
    host_dxf_path: Path,
    allowed_roots: Sequence[Path] = (),
) -> Path | None:
    """Resolve an Xref `.dxf` path strictly inside `host_dxf_path.parent` or `allowed_roots`."""
    if not raw_xref_path:
        return None
    normalized = raw_xref_path.replace("\\", "/")
    cand_rel = Path(normalized)
    roots = [host_dxf_path.parent.resolve(), *[Path(r).resolve() for r in allowed_roots]]

    candidates: list[Path] = []
    if not cand_rel.is_absolute():
        candidates.append((host_dxf_path.parent / cand_rel).resolve())
    else:
        candidates.append(cand_rel.resolve())
    # Also try basename next to host DXF (standard design-institute eTransmit flat bundle layout)
    candidates.append((host_dxf_path.parent / Path(normalized).name).resolve())
    if Path(normalized).suffix.lower() == ".dwg":
        candidates.append((host_dxf_path.parent / f"{Path(normalized).stem}.dxf").resolve())

    for cand in candidates:
        if not cand.is_file() or cand.suffix.lower() != ".dxf":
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


def extract_paperspace_viewports(doc: ezdxf.document.Drawing, layout_name: str) -> list[dict[str, Any]]:
    """Extract active PaperSpace `VIEWPORT` definitions (`id != 1`) with ModelSpace-to-PaperSpace transforms."""
    if layout_name not in doc.layouts or layout_name == "Model":
        return []
    layout = doc.layouts.get(layout_name)
    out: list[dict[str, Any]] = []
    for vp in layout.query("VIEWPORT"):
        vp_id = int(vp.dxf.get("id", 0) or 0)
        if vp_id == 1:
            # Viewport #1 is the overall PaperSpace camera itself, not a ModelSpace window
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
        mcx = float(v_center[0]) + float(v_target[0])
        mcy = float(v_center[1]) + float(v_target[1])
        scale = ph / vh
        mw = pw / scale
        twist_deg = float(vp.dxf.get("view_twist_angle", 0.0) or 0.0)
        out.append(
            {
                "handle": str(vp.dxf.handle).upper(),
                "viewport_id": vp_id,
                "paper_center": (pcx, pcy),
                "paper_size": (pw, ph),
                "paper_clip_box": (pcx - 0.5 * pw, pcy - 0.5 * ph, pcx + 0.5 * pw, pcy + 0.5 * ph),
                "model_center": (mcx, mcy),
                "model_size": (mw, vh),
                "model_crop_box": (mcx - 0.5 * mw, mcy - 0.5 * vh, mcx + 0.5 * mw, mcy + 0.5 * vh),
                "scale": scale,
                "twist_deg": twist_deg,
            }
        )
    return out


def _map_pt_to_paper(mx: float, my: float, vp_info: dict[str, Any]) -> tuple[float, float]:
    mcx, mcy = vp_info["model_center"]
    pcx, pcy = vp_info["paper_center"]
    sc = float(vp_info["scale"])
    dx, dy = mx - mcx, my - mcy
    tw = float(vp_info.get("twist_deg", 0.0))
    if abs(tw) > 1e-6:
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


def project_modelspace_primitives_through_viewport(
    ms_primitives: Sequence[dict[str, Any]],
    vp_info: dict[str, Any],
) -> list[dict[str, Any]]:
    """Transform and rectangularly clip ModelSpace Studio primitives into a PaperSpace `VIEWPORT`."""
    clip = vp_info["paper_clip_box"]
    xmin, ymin, xmax, ymax = clip
    sc = float(vp_info["scale"])
    projected: list[dict[str, Any]] = []

    for prim in ms_primitives:
        k = prim["k"]
        if k == "seg":
            x1, y1, x2, y2 = prim["d"]
            px1, py1 = _map_pt_to_paper(x1, y1, vp_info)
            px2, py2 = _map_pt_to_paper(x2, y2, vp_info)
            clipped = _liang_barsky_clip(px1, py1, px2, py2, clip)
            if clipped is not None:
                projected.append({**prim, "d": [round(v, 3) for v in clipped], "vp": vp_info["handle"]})
        elif k == "poly":
            pts = [_map_pt_to_paper(pt[0], pt[1], vp_info) for pt in prim["pts"]]
            pairs = list(zip(pts, pts[1:])) + ([(pts[-1], pts[0])] if prim.get("c") and len(pts) >= 3 else [])
            for (ax, ay), (bx, by) in pairs:
                clipped = _liang_barsky_clip(ax, ay, bx, by, clip)
                if clipped is not None:
                    projected.append(
                        {"k": "seg", "h": prim["h"], "l": prim["l"], "d": [round(v, 3) for v in clipped], "vp": vp_info["handle"]}
                    )
        elif k in {"circle", "arc"}:
            cx, cy, r = prim["d"][0], prim["d"][1], prim["d"][2]
            pcx, pcy = _map_pt_to_paper(cx, cy, vp_info)
            pr = r * sc
            if pcx + pr < xmin or pcx - pr > xmax or pcy + pr < ymin or pcy - pr > ymax:
                continue
            if pcx - pr >= xmin and pcx + pr <= xmax and pcy - pr >= ymin and pcy + pr <= ymax:
                if k == "circle":
                    projected.append({**prim, "d": [round(pcx, 3), round(pcy, 3), round(pr, 3)], "vp": vp_info["handle"]})
                else:
                    projected.append(
                        {**prim, "d": [round(pcx, 3), round(pcy, 3), round(pr, 3), prim["d"][3], prim["d"][4]], "vp": vp_info["handle"]}
                    )
            else:
                # Clip circle/arc crossing viewport boundary via chord discretization
                sa = radians(float(prim["d"][3])) if k == "arc" else 0.0
                ea = radians(float(prim["d"][4])) if k == "arc" else 2.0 * 3.14159265
                if ea <= sa:
                    ea += 2.0 * 3.14159265
                steps = 32
                prev_pt = (pcx + pr * cos(sa), pcy + pr * sin(sa))
                for st in range(1, steps + 1):
                    ang = sa + (ea - sa) * (st / steps)
                    cur_pt = (pcx + pr * cos(ang), pcy + pr * sin(ang))
                    clipped = _liang_barsky_clip(prev_pt[0], prev_pt[1], cur_pt[0], cur_pt[1], clip)
                    if clipped is not None:
                        projected.append(
                            {"k": "seg", "h": prim["h"], "l": prim["l"], "d": [round(v, 3) for v in clipped], "vp": vp_info["handle"]}
                        )
                    prev_pt = cur_pt
        elif k == "text":
            px, py = _map_pt_to_paper(prim["x"], prim["y"], vp_info)
            if xmin <= px <= xmax and ymin <= py <= ymax:
                projected.append(
                    {
                        **prim,
                        "x": round(px, 3),
                        "y": round(py, 3),
                        "s": round(max(float(prim["s"]) * sc, 1.0), 3),
                        "vp": vp_info["handle"],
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
