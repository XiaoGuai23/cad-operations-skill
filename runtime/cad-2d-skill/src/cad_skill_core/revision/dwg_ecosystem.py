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

from collections.abc import Mapping
import hashlib
import json
from math import cos, isfinite, pi, radians, sin
import os
from pathlib import Path
import re
import stat
from typing import Any, Callable, Sequence
import zlib

import ezdxf
from ezdxf.math import Vec3

from cad_skill_core.dxf_safety import dxf_file_stat_key, read_dxf_readonly_cached
from cad_skill_core.path_guard import MCPSandboxError, validate_safe_single_name

from .common import RevisionError, sha256_file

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

    for raw_cand in dict.fromkeys(raw_candidates):
        try:
            cand = raw_cand.resolve(strict=True)
            if not cand.is_file() or cand.suffix.lower() != ".dxf":
                continue
        except (OSError, ValueError, RuntimeError):
            continue
        # A canonical sibling already proves containment. A link escaping the
        # directory has a different resolved parent and still needs a root check.
        if str(cand.parent) == str(host_dxf_path.parent):
            return cand
        if not roots:
            for raw_root in dict.fromkeys((host_dxf_path.parent, *allowed_roots)):
                try:
                    roots.append(Path(raw_root).resolve())
                except (OSError, ValueError, RuntimeError):
                    continue
        for root in roots:
            try:
                cand.relative_to(root)
                return cand
            except ValueError:
                continue
    return None


def _lookup_xref_from_resolved_host(raw: str, host: Path, allowed_roots: Sequence[Path]) -> Path | None:
    """Hot lookup with an already canonical host. Recheck the leaf on every hit."""
    # On Windows the spelling in an INSERT can differ from the name on disk.
    # Cold and warm lookups must use the same canonical mount and layer stem.
    if os.name != "nt" and raw.lower().endswith(".dxf"):
        try:
            sibling = host.parent / validate_safe_single_name(raw)
            info = sibling.lstat()
        except (OSError, MCPSandboxError):
            pass
        else:
            # Only an ordinary file immediately under the verified parent can
            # avoid another realpath walk. All aliases use the full resolver.
            if stat.S_ISREG(info.st_mode) and not (getattr(info, "st_file_attributes", 0) & 0x400):
                return sibling
    return resolve_safe_xref_dxf_path(raw, host, allowed_roots)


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
        for opt_k in ("mc", "lw", "aci", "sub", "rgb", "lt"):
            if opt_k in prim:
                item[opt_k] = prim[opt_k]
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


_DWG_RELEASE_LABELS: dict[str, str] = {
    "AC1012": "R13",
    "AC1014": "R14",
    "AC1015": "R2000",
    "AC1018": "R2004",
    "AC1021": "R2007",
    "AC1024": "R2010",
    "AC1027": "R2013",
    "AC1032": "R2018",
}


def _canon_num(val: Any, ndigits: int = 6) -> float:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return 0.0
    if not isfinite(f):
        return 0.0
    r = round(f, ndigits)
    return 0.0 if r == 0.0 else r


def _canon_pt(pt: Any, ndigits: int = 6) -> list[float]:
    if pt is None:
        return [0.0, 0.0, 0.0]
    try:
        return [_canon_num(pt[0], ndigits), _canon_num(pt[1], ndigits), _canon_num(pt[2] if len(pt) > 2 else 0.0, ndigits)]
    except Exception:
        return [
            _canon_num(getattr(pt, "x", 0.0), ndigits),
            _canon_num(getattr(pt, "y", 0.0), ndigits),
            _canon_num(getattr(pt, "z", 0.0), ndigits),
        ]


def _canonicalize_dxf_entity(ent: Any) -> dict[str, Any]:
    dtype = str(ent.dxftype())
    dxf = ent.dxf
    handle = str(dxf.get("handle", "") or "").upper()
    layer = str(dxf.get("layer", "0") or "0")
    color = int(dxf.get("color", 256) or 256)
    linetype = str(dxf.get("linetype", "BYLAYER") or "BYLAYER").upper()
    lineweight = int(dxf.get("lineweight", -1) if dxf.hasattr("lineweight") else -1)
    true_color = int(dxf.get("true_color", 0) or 0) if dxf.hasattr("true_color") else 0

    geom: dict[str, Any] = {}
    if dtype == "LINE":
        geom = {"s": _canon_pt(dxf.get("start")), "e": _canon_pt(dxf.get("end"))}
    elif dtype == "CIRCLE":
        geom = {"c": _canon_pt(dxf.get("center")), "r": _canon_num(dxf.get("radius"))}
    elif dtype == "ARC":
        geom = {
            "c": _canon_pt(dxf.get("center")),
            "r": _canon_num(dxf.get("radius")),
            "sa": _canon_num(dxf.get("start_angle")),
            "ea": _canon_num(dxf.get("end_angle")),
        }
    elif dtype == "ELLIPSE":
        geom = {
            "c": _canon_pt(dxf.get("center")),
            "maj": _canon_pt(dxf.get("major_axis")),
            "rat": _canon_num(dxf.get("ratio", 1.0)),
            "sp": _canon_num(dxf.get("start_param", 0.0)),
            "ep": _canon_num(dxf.get("end_param", 2.0 * pi)),
        }
    elif dtype == "LWPOLYLINE":
        pts = [
            [_canon_num(p[0]), _canon_num(p[1]), _canon_num(p[2]), _canon_num(p[3]), _canon_num(p[4])]
            for p in ent.get_points("xyseb")
        ]
        geom = {
            "closed": bool(ent.closed),
            "elev": _canon_num(dxf.get("elevation", 0.0)),
            "cw": _canon_num(dxf.get("const_width", 0.0)),
            "thk": _canon_num(dxf.get("thickness", 0.0)),
            "pts": pts,
        }
    elif dtype == "POLYLINE":
        vpts = [
            [_canon_pt(v.dxf.get("location")), _canon_num(v.dxf.get("bulge", 0.0))]
            for v in getattr(ent, "vertices", ())
        ]
        geom = {"closed": bool(getattr(ent, "is_closed", False)), "vpts": vpts}
    elif dtype == "SPLINE":
        cpts = [_canon_pt(p) for p in getattr(ent, "control_points", ())]
        fpts = [_canon_pt(p) for p in getattr(ent, "fit_points", ())]
        geom = {"closed": bool(getattr(ent, "closed", False)), "deg": int(dxf.get("degree", 3) or 3), "cpts": cpts, "fpts": fpts}
    elif dtype in {"TEXT", "ATTRIB", "ATTDEF"}:
        geom = {
            "ins": _canon_pt(dxf.get("insert")),
            "ap": _canon_pt(dxf.get("align_point")) if dxf.hasattr("align_point") else None,
            "h": _canon_num(dxf.get("height", 2.5)),
            "rot": _canon_num(dxf.get("rotation", 0.0)),
            "w": _canon_num(dxf.get("width", 1.0)),
            "obl": _canon_num(dxf.get("oblique", 0.0)),
            "tgf": int(dxf.get("text_generation_flag", 0) or 0),
            "ha": int(dxf.get("halign", 0) or 0),
            "va": int(dxf.get("valign", 0) or 0),
            "sty": str(dxf.get("style", "Standard") or "Standard"),
            "tag": str(dxf.get("tag", "") or "") if dtype in {"ATTRIB", "ATTDEF"} else "",
            "flg": int(dxf.get("flags", 0) or 0) if dtype in {"ATTRIB", "ATTDEF"} else 0,
            "txt": str(dxf.get("text", "") or ""),
        }
    elif dtype == "MTEXT":
        raw_txt = getattr(ent, "text", None)
        if raw_txt is None:
            raw_txt = dxf.__dict__.get("text", "")
        geom = {
            "ins": _canon_pt(dxf.__dict__.get("insert")),
            "h": _canon_num(dxf.__dict__.get("char_height", 2.5)),
            "rot": _canon_num(dxf.__dict__.get("rotation", 0.0)),
            "ap": int(dxf.__dict__.get("attachment_point", 1) or 1),
            "w": _canon_num(dxf.__dict__.get("width", 0.0)),
            "td": _canon_pt(dxf.__dict__.get("text_direction")) if dxf.__dict__.get("text_direction") is not None else None,
            "txt": str(raw_txt or ""),
        }
    elif dtype == "INSERT":
        attribs = sorted(
            (
                str(att.dxf.__dict__.get("tag", "") or ""),
                str(att.dxf.__dict__.get("text", "") or ""),
                _canon_pt(att.dxf.__dict__.get("insert")),
                _canon_pt(att.dxf.__dict__.get("align_point")) if att.dxf.__dict__.get("align_point") is not None else None,
                int(att.dxf.__dict__.get("halign", 0) or 0),
                int(att.dxf.__dict__.get("valign", 0) or 0),
                int(att.dxf.__dict__.get("invisible", 0) or 0),
                int(att.dxf.__dict__.get("flags", 0) or 0),
            )
            for att in getattr(ent, "attribs", ())
        )
        geom = {
            "blk": str(dxf.__dict__.get("name", "") or ""),
            "ins": _canon_pt(dxf.__dict__.get("insert")),
            "sc": [
                _canon_num(dxf.__dict__.get("xscale", 1.0)),
                _canon_num(dxf.__dict__.get("yscale", 1.0)),
                _canon_num(dxf.__dict__.get("zscale", 1.0)),
            ],
            "rot": _canon_num(dxf.__dict__.get("rotation", 0.0)),
            "rc": int(dxf.__dict__.get("row_count", 1) or 1),
            "cc": int(dxf.__dict__.get("column_count", 1) or 1),
            "rs": _canon_num(dxf.__dict__.get("row_spacing", 0.0)),
            "cs": _canon_num(dxf.__dict__.get("column_spacing", 0.0)),
            "att": attribs,
        }
    elif dtype == "DIMENSION":
        meas: float | None = None
        try:
            meas = _canon_num(ent.get_measurement())
        except Exception:
            if dxf.hasattr("actual_measurement"):
                meas = _canon_num(dxf.get("actual_measurement"))
        geom = {
            "dt": int(dxf.get("dimtype", 0) or 0),
            "dp1": _canon_pt(dxf.get("defpoint")),
            "dp2": _canon_pt(dxf.get("defpoint2")) if dxf.hasattr("defpoint2") else None,
            "dp3": _canon_pt(dxf.get("defpoint3")) if dxf.hasattr("defpoint3") else None,
            "dp4": _canon_pt(dxf.get("defpoint4")) if dxf.hasattr("defpoint4") else None,
            "txt": str(dxf.get("text", "") or ""),
            "meas": meas,
        }
    elif dtype == "HATCH":
        canon_paths: list[dict[str, Any]] = []
        for hp in getattr(ent, "paths", ()):
            if hasattr(hp, "vertices"):
                verts_h = [
                    [
                        _canon_num(v[0]),
                        _canon_num(v[1]),
                        _canon_num(v[2] if len(v) > 2 else 0.0),
                    ]
                    for v in getattr(hp, "vertices", ())
                ]
                canon_paths.append(
                    {
                        "k": "poly",
                        "closed": bool(getattr(hp, "is_closed", True)),
                        "flags": int(getattr(hp, "path_type_flags", 0) or 0),
                        "v": verts_h,
                    }
                )
            elif hasattr(hp, "edges"):
                edges_h: list[dict[str, Any]] = []
                for ed in getattr(hp, "edges", ()):
                    et = str(getattr(ed, "EDGE_TYPE", type(ed).__name__))
                    if hasattr(ed, "start") and hasattr(ed, "end"):
                        edges_h.append({"t": et, "s": _canon_pt(ed.start), "e": _canon_pt(ed.end)})
                    elif hasattr(ed, "center") and hasattr(ed, "radius"):
                        edges_h.append(
                            {
                                "t": et,
                                "c": _canon_pt(ed.center),
                                "r": _canon_num(ed.radius),
                                "sa": _canon_num(getattr(ed, "start_angle", 0.0)),
                                "ea": _canon_num(getattr(ed, "end_angle", 360.0)),
                                "ccw": bool(getattr(ed, "ccw", True)),
                            }
                        )
                    elif hasattr(ed, "center") and hasattr(ed, "major_axis"):
                        edges_h.append(
                            {
                                "t": et,
                                "c": _canon_pt(ed.center),
                                "maj": _canon_pt(ed.major_axis),
                                "rat": _canon_num(getattr(ed, "ratio", 1.0)),
                                "sa": _canon_num(getattr(ed, "start_angle", 0.0)),
                                "ea": _canon_num(getattr(ed, "end_angle", 360.0)),
                            }
                        )
                    else:
                        cpts_e = [_canon_pt(p) for p in getattr(ed, "control_points", ())]
                        fpts_e = [_canon_pt(p) for p in getattr(ed, "fit_points", ())]
                        edges_h.append({"t": et, "cpts": cpts_e, "fpts": fpts_e})
                canon_paths.append(
                    {
                        "k": "edge",
                        "flags": int(getattr(hp, "path_type_flags", 0) or 0),
                        "e": edges_h,
                    }
                )
        geom = {
            "pat": str(dxf.get("pattern_name", "SOLID") or "SOLID"),
            "solid": int(dxf.get("solid_fill", 1) or 0),
            "scale": _canon_num(dxf.get("pattern_scale", 1.0)) if dxf.hasattr("pattern_scale") else 1.0,
            "ang": _canon_num(dxf.get("pattern_angle", 0.0)) if dxf.hasattr("pattern_angle") else 0.0,
            "paths": len(canon_paths),
            "boundary": canon_paths,
        }
    elif dtype in {"SOLID", "TRACE", "3DFACE"}:
        geom = {k: _canon_pt(dxf.get(k)) for k in ("vtx0", "vtx1", "vtx2", "vtx3") if dxf.hasattr(k)}
    elif dtype == "POINT":
        geom = {"loc": _canon_pt(dxf.get("location"))}
    elif dtype == "LEADER":
        geom = {"vts": [_canon_pt(v) for v in getattr(ent, "vertices", ())]}
    elif dtype in {"MLEADER", "MULTILEADER"}:
        ctx_obj = getattr(ent, "context", None)
        mtext_ctx = getattr(ctx_obj, "mtext", None) if ctx_obj is not None else None
        geom = {"txt": str(getattr(mtext_ctx, "default_content", "") or "")}
    elif dtype == "VIEWPORT":
        geom = {
            "id": int(dxf.get("id", 0) or 0),
            "status": int(dxf.get("status", 0) or 0),
            "c": _canon_pt(dxf.get("center")),
            "w": _canon_num(dxf.get("width", 0.0)),
            "h": _canon_num(dxf.get("height", 0.0)),
            "vh": _canon_num(dxf.get("view_height", 0.0)),
        }

    raw_d = dxf.__dict__
    extrusion = (
        _canon_pt(raw_d["extrusion"])
        if raw_d.get("extrusion") is not None
        else [0.0, 0.0, 1.0]
    )
    return {
        "h": handle,
        "t": dtype,
        "l": layer,
        "c": color,
        "tc": true_color,
        "lt": linetype,
        "lw": lineweight,
        "lts": _canon_num(raw_d.get("ltscale", 1.0)),
        "inv": int(raw_d.get("invisible", 0) or 0),
        "thk": _canon_num(raw_d.get("thickness", 0.0)),
        "ext": extrusion,
        "g": geom,
    }


_DXF_STAT_SHA_GUARD: dict[tuple[Any, ...], str] = {}
_DXF_GRAPH_DIGEST_SHA_CACHE: dict[str, dict[str, Any]] = {}


def _f6(val: Any) -> str:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return "0.000000"
    if not isfinite(f):
        return "0.000000"
    return f"{f + 0.0:.6f}"


def _fpt(pt: Any) -> str:
    if pt is None:
        return "0.000000,0.000000,0.000000"
    try:
        x = float(pt.x)
        y = float(pt.y)
        z = float(pt.z)
        if isfinite(x) and isfinite(y) and isfinite(z):
            return f"{x + 0.0:.6f},{y + 0.0:.6f},{z + 0.0:.6f}"
    except AttributeError:
        pass
    p = _canon_pt(pt)
    return f"{p[0] + 0.0:.6f},{p[1] + 0.0:.6f},{p[2] + 0.0:.6f}"


class _GraphNumbers(dict[float, str]):
    """One drawing only. Cache float formatting, never an entity or digest."""
    def __missing__(self, key: float) -> str:
        value = _f6(key)
        if len(self) >= 4096:
            self.clear()
        self[key] = value
        return value

    def number(self, value: Any) -> str:
        return self[value] if type(value) is float else _f6(value)

    def point(self, pt: Any) -> str:
        if type(pt) is Vec3 and isfinite(pt.x) and isfinite(pt.y) and isfinite(pt.z):
            return f"{self[pt.x]},{self[pt.y]},{self[pt.z]}"
        return _fpt(pt)


_STYLE_FIELDS = frozenset(("color", "linetype", "lineweight", "true_color", "invisible",
                           "ltscale", "thickness", "extrusion"))


def _graph_style(raw: dict[str, Any]) -> tuple[str, str]:
    color = int(raw.get("color", 256) or 256)
    linetype = str(raw.get("linetype") or "BYLAYER").upper()
    lineweight = int(raw["lineweight"]) if "lineweight" in raw and raw["lineweight"] is not None else -1
    true_color = int(raw["true_color"] or 0) if "true_color" in raw and raw["true_color"] is not None else 0
    invisible = int(raw.get("invisible", 0) or 0)
    ltscale = _f6(raw["ltscale"]) if "ltscale" in raw and raw["ltscale"] is not None else "1.000000"
    thickness = _f6(raw["thickness"]) if "thickness" in raw and raw["thickness"] is not None else "0.000000"
    ext_s = _fpt(raw["extrusion"]) if "extrusion" in raw else "0.000000,0.000000,1.000000"

    style = (
        f"v2|{color}|{true_color}|"
        f"{len(linetype)}:{linetype}|{lineweight}|{ltscale}|{invisible}|{thickness}|{ext_s}|"
    )
    return thickness, style


_DEFAULT_GRAPH_STYLE = _graph_style({})


def _fast_entity_digest_record(ent: Any, numbers: _GraphNumbers | None = None) -> tuple[str, bytes]:
    """Build a compact deterministic canonical `(dtype, token_bytes)` without per-entity `json.dumps`."""
    if numbers is None:
        numbers = _GraphNumbers()
    dtype: str = getattr(ent, "DXFTYPE", None) or str(ent.dxftype())
    dxf = ent.dxf
    raw: dict[str, Any] = dxf.__dict__
    handle = str(raw.get("handle") or "").upper()
    layer = str(raw.get("layer") or "0")
    thickness, style = _DEFAULT_GRAPH_STYLE if _STYLE_FIELDS.isdisjoint(raw) else _graph_style(raw)
    g_str: str | None = None
    if dtype == "LINE":
        g_str = f"L|{numbers.point(raw.get('start'))}|{numbers.point(raw.get('end'))}"
    elif dtype == "CIRCLE":
        g_str = f"C|{numbers.point(raw.get('center'))}|{numbers.number(raw.get('radius', 0.0))}"
    elif dtype == "ARC":
        g_str = (
            f"A|{numbers.point(raw.get('center'))}|{numbers.number(raw.get('radius', 0.0))}|"
            f"{numbers.number(raw.get('start_angle', 0.0))}|{numbers.number(raw.get('end_angle', 0.0))}"
        )
    elif dtype == "LWPOLYLINE":
        lw_obj = getattr(ent, "lwpoints", None)
        lw_vals = getattr(lw_obj, "values", None) if lw_obj is not None else None
        if lw_vals is not None and hasattr(lw_vals, "tolist"):
            rows = lw_vals.tolist()
        else:
            rows = ent.get_points("xyseb")
        number = numbers.number
        pts_tok = ";".join(
            f"{number(r[0])},{number(r[1])},{number(r[2])},{number(r[3])},{number(r[4])}" for r in rows
        )
        elev_s = numbers.number(raw.get("elevation", 0.0))
        cw_s = numbers.number(raw.get("const_width", 0.0))
        g_str = f"LW|{1 if ent.closed else 0}|{elev_s}|{cw_s}|{thickness}|{pts_tok}"
    elif dtype in {"TEXT", "ATTRIB", "ATTDEF"}:
        txt = str(raw.get("text") or "")
        ap_s = "-" if raw.get("align_point") is None else numbers.point(raw.get("align_point"))
        ha_i = int(raw.get("halign", 0) or 0)
        va_i = int(raw.get("valign", 0) or 0)
        w_s = numbers.number(raw.get("width", 1.0))
        obl_s = numbers.number(raw.get("oblique", 0.0))
        tgf_i = int(raw.get("text_generation_flag", 0) or 0)
        sty_s = str(raw.get("style") or "Standard")
        tag_s = str(raw.get("tag") or "") if dtype in {"ATTRIB", "ATTDEF"} else ""
        flg_i = int(raw.get("flags", 0) or 0) if dtype in {"ATTRIB", "ATTDEF"} else 0
        g_str = (
            f"T|{numbers.point(raw.get('insert'))}|{ap_s}|{numbers.number(raw.get('height', 2.5))}|"
            f"{numbers.number(raw.get('rotation', 0.0))}|{w_s}|{obl_s}|{tgf_i}|{ha_i}|{va_i}|"
            f"{len(sty_s)}:{sty_s}|{len(tag_s)}:{tag_s}|{flg_i}|{len(txt)}:{txt}"
        )
    elif dtype == "MTEXT":
        raw_txt = getattr(ent, "text", None)
        if raw_txt is None:
            raw_txt = raw.get("text", "")
        txt_m = str(raw_txt or "")
        att_p = int(raw.get("attachment_point", 1) or 1)
        mw_s = numbers.number(raw.get("width", 0.0))
        td_s = "-" if raw.get("text_direction") is None else numbers.point(raw.get("text_direction"))
        g_str = (
            f"MT|{numbers.point(raw.get('insert'))}|{numbers.number(raw.get('char_height', 2.5))}|"
            f"{numbers.number(raw.get('rotation', 0.0))}|{att_p}|{mw_s}|{td_s}|{len(txt_m)}:{txt_m}"
        )
    elif dtype == "HATCH":
        hp_list = getattr(ent, "paths", ())
        can_fast_h = True
        p_parts: list[str] = []
        for hp in hp_list:
            if hasattr(hp, "vertices"):
                vs = ";".join(
                    f"{numbers.number(v[0])},{numbers.number(v[1])},{numbers.number(v[2] if len(v) > 2 else 0.0)}"
                    for v in getattr(hp, "vertices", ())
                )
                p_parts.append(
                    f"P:{1 if getattr(hp, 'is_closed', True) else 0}:{int(getattr(hp, 'path_type_flags', 0) or 0)}:{vs}"
                )
            else:
                can_fast_h = False
                break
        if can_fast_h:
            pat = str(raw.get("pattern_name") or "SOLID")
            sol = int(raw.get("solid_fill", 1) or 0)
            sc_h = numbers.number(raw["pattern_scale"]) if "pattern_scale" in raw else "1.000000"
            ang_h = numbers.number(raw["pattern_angle"]) if "pattern_angle" in raw else "0.000000"
            g_str = f"H|{len(pat)}:{pat}|{sol}|{sc_h}|{ang_h}|{len(p_parts)}|{'/'.join(p_parts)}"

    if g_str is not None:
        return dtype, f"{dtype}\x1f{layer}\x1f{handle}\x1f{style}{g_str}".encode("utf-8")

    rec = _canonicalize_dxf_entity(ent)
    rec_bytes = json.dumps(rec, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    prefix = f"{rec['t']}\x1f{rec['l']}\x1f{rec['h']}\x1f".encode("utf-8")
    return rec["t"], prefix + rec_bytes


def _remember_graph_digest(file_sha: str, record: dict[str, Any]) -> None:
    _DXF_GRAPH_DIGEST_SHA_CACHE[file_sha] = dict(record)
    if len(_DXF_GRAPH_DIGEST_SHA_CACHE) > 64:
        _DXF_GRAPH_DIGEST_SHA_CACHE.pop(next(iter(_DXF_GRAPH_DIGEST_SHA_CACHE)), None)


def _standalone_delivery_graph(path: Path, file_sha: str, parsed: Any) -> dict[str, Any]:
    """Index a fresh, byte-bound private delivery parse before plotting.

    This is internal to the large-sheet reader. Do not pass caller-provided
    drawings: only that reader verifies the buffer against the source digest.
    """
    cached = _DXF_GRAPH_DIGEST_SHA_CACHE.get(file_sha)
    if cached is not None:
        return dict(cached)
    result = compute_dxf_entity_graph_digest(parsed)
    if not result["xref_count"]:
        if sha256_file(path) != file_sha:
            raise ValueError("DXF changed while computing the delivery entity graph")
        _remember_graph_digest(file_sha, result)
    return result


def compute_dxf_entity_graph_digest(
    dxf_path_or_doc: Path | str | ezdxf.document.Drawing,
    *,
    allowed_xref_roots: Sequence[Path] = (),
    dxf_doc: Any | None = None,
    _seen_xref_paths: frozenset[Path] = frozenset(),
) -> dict[str, Any]:
    """Compute a canonical, order-independent SHA-256 structural digest over a DXF entity graph."""
    host_path: Path | None = None
    live_file_sha: str | None = None
    if isinstance(dxf_path_or_doc, (Path, str)):
        if dxf_doc is not None:
            host_path = Path(dxf_path_or_doc).expanduser().resolve(strict=False)
            doc = dxf_doc
        else:
            raw = (dxf_path_or_doc if isinstance(dxf_path_or_doc, Path) and dxf_path_or_doc.is_absolute()
                   else Path(dxf_path_or_doc).expanduser())
            live_file_sha = sha256_file(raw)
            cached_res = _DXF_GRAPH_DIGEST_SHA_CACHE.get(live_file_sha)
            if cached_res is not None:
                return dict(cached_res)
            # The content-only cache never stores external references. Resolve the
            # host and validate references normally whenever a parse is needed.
            host_path, stat_key = dxf_file_stat_key(raw)
            prev_sha = _DXF_STAT_SHA_GUARD.get(stat_key)
            if prev_sha is not None and prev_sha != live_file_sha:
                # Defend against same-size in-place file tampering or `os.utime` timestamp spoofing
                doc = ezdxf.readfile(host_path)
            else:
                doc = read_dxf_readonly_cached(host_path)
            _DXF_STAT_SHA_GUARD[stat_key] = live_file_sha
            if len(_DXF_STAT_SHA_GUARD) > 128:
                _DXF_STAT_SHA_GUARD.pop(next(iter(_DXF_STAT_SHA_GUARD)))
    else:
        doc = dxf_path_or_doc

    header_vars = {
        "$ACADVER": str(doc.header.get("$ACADVER", "AC1027") or "AC1027"),
        "$INSUNITS": int(doc.header.get("$INSUNITS", 0) or 0),
        "$DIMLFAC": _canon_num(doc.header.get("$DIMLFAC", 1.0)),
        "$MEASUREMENT": int(doc.header.get("$MEASUREMENT", 1) or 1),
    }

    numbers = _GraphNumbers()
    layers_canon: list[dict[str, Any]] = []
    for lyr in doc.layers:
        ldxf = lyr.dxf
        lraw = ldxf.__dict__
        lname = str(lraw.get("name") or "0")
        layers_canon.append(
            {
                "name": lname,
                "color": int(lraw.get("color", 7) or 7),
                "linetype": str(lraw.get("linetype") or "CONTINUOUS").upper(),
                "lineweight": int(lraw["lineweight"]) if "lineweight" in lraw and lraw["lineweight"] is not None else -3,
                "off": bool(lyr.is_off()),
                "frozen": bool(lyr.is_frozen()),
            }
        )
    layers_canon.sort(key=lambda item: (item["name"].casefold(), item["name"]))

    layouts_canon: list[dict[str, Any]] = []
    total_entities = 0
    dyn_count = 0
    xref_count = 0
    proxy_count = 0
    for layout_name in sorted(layout.name for layout in doc.layouts):
        layout = doc.layouts.get(layout_name)
        ent_bytes_list: list[bytes] = []
        for ent in layout:
            if not getattr(ent, "is_alive", True):
                continue
            dt_e, rec_b = _fast_entity_digest_record(ent, numbers)
            ent_bytes_list.append(rec_b)
            # Scan ALL layouts (ModelSpace + every PaperSpace layout) for XREF, proxy, and dynamic blocks
            if dt_e == "ACAD_PROXY_ENTITY":
                proxy_count += 1
            elif dt_e == "INSERT":
                is_xr, _ = is_xref_insert(doc, ent)
                if is_xr:
                    xref_count += 1
                elif is_dynamic_block_insert(doc, ent):
                    dyn_count += 1
        ent_bytes_list.sort()
        total_entities += len(ent_bytes_list)
        lay_hasher = hashlib.sha256()
        if ent_bytes_list:
            lay_hasher.update(b"\n".join(ent_bytes_list))
        layouts_canon.append(
            {
                "layout": layout_name,
                "entity_count": len(ent_bytes_list),
                "entities_sha256": lay_hasher.hexdigest(),
            }
        )

    blocks_canon: list[dict[str, Any]] = []
    xref_block_defs = 0
    dyn_block_defs = 0
    active_seen_xrefs = (_seen_xref_paths | {host_path}) if host_path is not None else _seen_xref_paths
    for blk in doc.blocks:
        bname = str(blk.name or "")
        bname_low = bname.lower()
        if bname_low in {"*model_space", "*paper_space"} or bname_low.startswith("*paper_space"):
            continue
        blk_rec = getattr(blk, "block", None)
        base_pt_canon = _canon_pt(blk_rec.dxf.get("base_point")) if blk_rec is not None else [0.0, 0.0, 0.0]
        base_pt_s = _fpt(blk_rec.dxf.get("base_point")) if blk_rec is not None else "0.000000,0.000000,0.000000"
        blk_flags = int(blk_rec.dxf.get("flags", 0) or 0) if blk_rec is not None else 0
        blk_xref_path = str(blk_rec.dxf.get("xref_path", "") or "").strip() if blk_rec is not None else ""
        is_blk_xref = bool(
            blk_rec is not None
            and (blk_rec.is_xref or blk_rec.is_xref_overlay or (blk_flags & 12) or blk_xref_path)
        )
        if is_blk_xref:
            xref_block_defs += 1
        else:
            if _DYN_BLOCK_NAME_RE.match(bname):
                dyn_block_defs += 1
            elif getattr(blk.block_record, "has_extension_dict", False):
                try:
                    bx = blk.block_record.get_extension_dict()
                    if any(str(k) in _DYN_EXT_DICT_KEYS or "ENHANCEDBLOCK" in str(k).upper() for k in bx.keys()):
                        dyn_block_defs += 1
                except Exception:
                    pass

        ext_xref_dig = ""
        if is_blk_xref and blk_xref_path and host_path is not None and len(active_seen_xrefs) < 8:
            resolved_xr = resolve_safe_xref_dxf_path(blk_xref_path, host_path, allowed_xref_roots)
            if resolved_xr is not None and resolved_xr not in active_seen_xrefs:
                try:
                    sub_dig = compute_dxf_entity_graph_digest(
                        resolved_xr,
                        allowed_xref_roots=allowed_xref_roots,
                        _seen_xref_paths=active_seen_xrefs | {resolved_xr},
                    )
                    ext_xref_dig = str(sub_dig.get("digest_sha256") or "")
                except Exception:
                    ext_xref_dig = "xref_error"

        blk_ents: list[bytes] = []
        for child in blk:
            if not getattr(child, "is_alive", True):
                continue
            dt_c, crec_b = _fast_entity_digest_record(child, numbers)
            blk_ents.append(crec_b)
            if dt_c == "ACAD_PROXY_ENTITY":
                proxy_count += 1
        blk_ents.sort()
        blk_hasher = hashlib.sha256()
        blk_hasher.update(
            f"BLK_HDR|{base_pt_s}|{blk_flags}|{len(blk_xref_path)}:{blk_xref_path}|{ext_xref_dig}\n".encode("utf-8")
        )
        if blk_ents:
            blk_hasher.update(b"\n".join(blk_ents))
        blocks_canon.append(
            {
                "name": bname,
                "count": len(blk_ents),
                "base_point": base_pt_canon,
                "flags": blk_flags,
                "xref_path": blk_xref_path,
                "sha256": blk_hasher.hexdigest(),
            }
        )
    blocks_canon.sort(key=lambda b: (b["name"].casefold(), b["name"]))
    if xref_count == 0 and xref_block_defs > 0:
        xref_count = xref_block_defs
    if dyn_count == 0 and dyn_block_defs > 0:
        dyn_count = dyn_block_defs

    canonical_payload = {
        "schema": "cad-dxf-entity-graph-digest/v1",
        "header": header_vars,
        "layers": layers_canon,
        "layouts": layouts_canon,
        "blocks": blocks_canon,
        "ecosystem": {
            "dynamic_block_count": dyn_count,
            "xref_count": xref_count,
            "proxy_entity_count": proxy_count,
        },
    }
    digest_sha256 = hashlib.sha256(
        json.dumps(canonical_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()

    result_dict = {
        "schema": "cad-dxf-entity-graph-digest/v1",
        "status": "verified",
        "entity_count": total_entities,
        "layer_count": len(layers_canon),
        "layout_count": len(layouts_canon),
        "block_count": len(blocks_canon),
        "dynamic_block_count": dyn_count,
        "xref_count": xref_count,
        "proxy_entity_count": proxy_count,
        "digest_sha256": digest_sha256,
        "entity_graph_sha256": digest_sha256,
    }
    if live_file_sha is not None and xref_count == 0 and xref_block_defs == 0:
        if sha256_file(host_path) != live_file_sha:
            raise ValueError("DXF changed while computing its entity graph")
        _remember_graph_digest(live_file_sha, result_dict)
    return result_dict


def compute_dwg_structure_digest(
    dwg_path: Path | str | None = None,
    *,
    converter_status: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute a structural `AC10xx` header/section-map/CRC digest for a `.dwg` artifact.

    When `dwg_path` is None and the LibreDWG writer and reader are not both ready,
    records `status="converter_unavailable"` honestly without spoofing a fake DWG digest.
    """
    if dwg_path is None:
        if converter_status is None:
            from cad_skill_core.cad_drivers.native_ops import probe_dwg_converter_status

            # File availability can change without a PATH or directory change.
            # Only an explicitly supplied, request-scoped snapshot may be reused.
            conv = probe_dwg_converter_status(libredwg_only=True)
        else:
            conv = dict(converter_status)
        export_ready = bool(conv.get("export_ready"))
        leaf_status = "not_provided" if export_ready else "converter_unavailable"
        sentinel = f"cad-dwg-structure-digest/v1:{leaf_status}".encode("utf-8")
        return {
            "schema": "cad-dwg-structure-digest/v1",
            "status": leaf_status,
            "dwg_present": False,
            "acad_magic": None,
            "release_label": None,
            "file_size": 0,
            "header_crc32": None,
            "section_window_crc32": None,
            "section_window_sha256": None,
            "file_sha256": None,
            "active_driver": conv.get("active_driver"),
            "digest_sha256": hashlib.sha256(sentinel).hexdigest(),
        }

    resolved = Path(dwg_path).expanduser().resolve(strict=True)
    if resolved.suffix.lower() != ".dwg":
        raise ValueError(f"DWG artifact must have .dwg extension, got {resolved.suffix!r}")
    raw = resolved.read_bytes()
    fsize = len(raw)
    if fsize < 128:
        raise ValueError(f"DWG file truncated below minimum 128-byte structural header ({fsize} bytes)")
    try:
        magic = raw[:6].decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError("DWG file header lacks valid ASCII AC10xx magic") from exc
    if magic not in _DWG_RELEASE_LABELS:
        raise ValueError(f"Unsupported or invalid DWG version magic: {magic!r}")
    min_header_bytes = 256 if magic in {"AC1018", "AC1021", "AC1024", "AC1027", "AC1032"} else 128
    if fsize < min_header_bytes:
        raise ValueError(
            f"DWG {magic} file truncated below minimum {min_header_bytes}-byte structural header ({fsize} bytes)"
        )
    if not any(b != 0 for b in raw[6:min(fsize, 512)]):
        raise ValueError("DWG file contains zero-filled forged header/section map")

    # Official R13-R2018 DWG header structural invariants:
    #   - offsets 0x07..0x09 are three reserved 0x00 bytes
    #   - offset 0x0D..0x10 is uint32 LE preview_seeker strictly within [0x15, fsize)
    #   - offset 0x13..0x14 is uint16 LE AutoCAD codepage ID (0..128)
    if raw[7:10] != b"\x00\x00\x00":
        raise ValueError("DWG header reserved zero-zone (0x07..0x09) corrupted or forged")
    maint_ver = int(raw[6])
    preview_seeker = int.from_bytes(raw[13:17], "little")
    if preview_seeker < 21 or preview_seeker >= fsize:
        raise ValueError(
            f"DWG header preview seeker offset ({preview_seeker}) out of valid file bounds [21, {fsize})"
        )
    codepage_le16 = int.from_bytes(raw[19:21], "little")
    if codepage_le16 > 128:
        raise ValueError(f"DWG header codepage ({codepage_le16}) outside valid AutoCAD codepage table")
    header_crc32 = f"{zlib.crc32(raw[:128]) & 0xFFFFFFFF:08x}"
    section_window = raw[6:min(fsize, 4096)]
    section_window_crc32 = f"{zlib.crc32(section_window) & 0xFFFFFFFF:08x}"
    section_window_sha256 = hashlib.sha256(raw[6:min(fsize, 65536)]).hexdigest()
    file_sha256 = hashlib.sha256(raw).hexdigest()

    struct_token = (
        f"cad-dwg-structure-digest/v1:verified:{magic}:{maint_ver}:{codepage_le16}:"
        f"{preview_seeker}:{fsize}:{header_crc32}:{section_window_crc32}:"
        f"{section_window_sha256}:{file_sha256}"
    )
    digest_sha256 = hashlib.sha256(struct_token.encode("utf-8")).hexdigest()
    return {
        "schema": "cad-dwg-structure-digest/v1",
        "status": "verified",
        "dwg_present": True,
        "acad_magic": magic,
        "release_label": _DWG_RELEASE_LABELS[magic],
        "maintenance_version": maint_ver,
        "codepage_le16": codepage_le16,
        "preview_seeker_offset": preview_seeker,
        "file_size": fsize,
        "header_crc32": header_crc32,
        "section_window_crc32": section_window_crc32,
        "section_window_sha256": section_window_sha256,
        "file_sha256": file_sha256,
        "digest_sha256": digest_sha256,
    }

