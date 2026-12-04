"""General 3D-to-2D Hidden-Line Removal (HLR) & Section Projector.

Projects arbitrary external 3D models (`.step`, `.stl`, `.glb`) or `SolidMesh3D` instances into
GB/T first-angle 2D orthographic multi-views (`front`, `top`, `left`) with:
- Exact ray-triangle occlusion Hidden-Line Removal (`OUTLINE` visible contours + `HIDDEN` occluded edges),
- Circular loop recognition (`CircularEntity`) so `⌀` diameter dimensions bind natively,
- Optional full / half cutting-plane section views (`section_mode="full"|"half"`) with closed `HATCH` (`ANSI31`).
"""

from __future__ import annotations

from collections import defaultdict
from math import acos, cos, hypot, isclose, pi, radians
from pathlib import Path
import struct
from typing import Any, Literal

import numpy as np

from cad_skill_core.geometry.entities import CircularEntity, DrawingEntity, HatchEntity, LineEntity
from cad_skill_core.layout import LayoutOverflowError, plan_layout
from cad_skill_core.schema import DrawingSpec
from cad_skill_core.standards import load_standard

from .exporters import read_assembly_glb_parts, read_assembly_step_parts
from .mesh_kernel import SolidMesh3D


def load_3d_mesh_from_file(path: Path | str) -> SolidMesh3D:
    """Load an external `.step`/`.stp`, `.stl`, or `.glb` file into a welded `SolidMesh3D`."""
    p = Path(path).expanduser().resolve(strict=True)
    ext = p.suffix.lower()

    # Optional OpenCASCADE analytic STEP reader when `build123d` is installed
    if ext in {".step", ".stp"}:
        try:
            import build123d as bd  # type: ignore[import-not-found]
            import tempfile

            shape = bd.import_step(str(p))
            with tempfile.TemporaryDirectory() as td:
                stl_tmp = Path(td) / "tess.stl"
                bd.export_stl(shape, str(stl_tmp), tolerance=0.05, angular_tolerance=0.1)
                return _load_stl_file(stl_tmp)
        except Exception:
            parts = read_assembly_step_parts(p)
            all_tris = np.vstack([t for t, _ in parts.values()])
            return _weld_triangles_to_mesh(all_tris)

    if ext == ".stl":
        return _load_stl_file(p)

    if ext == ".glb":
        parts = read_assembly_glb_parts(p)
        all_tris = np.vstack([t for t, _ in parts.values()])
        return _weld_triangles_to_mesh(all_tris)

    raise ValueError(f"unsupported 3D model format for HLR projection: {p.suffix!r} (expected .step, .stp, .stl, .glb)")


def _load_stl_file(path: Path) -> SolidMesh3D:
    raw = path.read_bytes()
    if len(raw) >= 84:
        tri_cnt = struct.unpack_from("<I", raw, 80)[0]
        if 84 + tri_cnt * 50 == len(raw) and tri_cnt > 0:
            dt = np.dtype([("n", "<f4", (3,)), ("v", "<f4", (3, 3)), ("attr", "<u2")])
            recs = np.frombuffer(raw, dtype=dt, count=tri_cnt, offset=84)
            return _weld_triangles_to_mesh(recs["v"].astype(np.float64))
    # ASCII STL fallback
    verts_list: list[tuple[float, float, float]] = []
    for line in raw.decode("utf-8", errors="ignore").splitlines():
        tok = line.strip().split()
        if len(tok) == 4 and tok[0].lower() == "vertex":
            verts_list.append((float(tok[1]), float(tok[2]), float(tok[3])))
    if len(verts_list) < 3 or len(verts_list) % 3 != 0:
        raise ValueError(f"invalid or empty STL file: {path}")
    tris = np.asarray(verts_list, dtype=np.float64).reshape(-1, 3, 3)
    return _weld_triangles_to_mesh(tris)


def _weld_triangles_to_mesh(tris: np.ndarray) -> SolidMesh3D:
    flat = tris.reshape(-1, 3)
    quant = np.round(flat * 10000.0).astype(np.int64)
    _, first_idx, inv = np.unique(quant, axis=0, return_index=True, return_inverse=True)
    verts = flat[first_idx]
    faces = inv.reshape(-1, 3).astype(np.int32)
    mins = verts.min(axis=0)
    maxs = verts.max(axis=0)
    mesh = SolidMesh3D(
        vertices=verts,
        faces=faces,
        expected_volume_mm3=1.0,
        expected_bbox_mm=(float(mins[0]), float(mins[1]), float(mins[2]), float(maxs[0]), float(maxs[1]), float(maxs[2])),
    )
    return SolidMesh3D(
        vertices=verts,
        faces=faces,
        expected_volume_mm3=abs(mesh.signed_volume_mm3()),
        expected_bbox_mm=mesh.actual_bbox_mm(),
    )


def _view_basis(view_name: str) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return `(u_axis, v_axis, depth_toward_viewer_axis)` in GB/T first-angle projection."""
    if view_name == "front":
        # Viewer looks from -Y toward +Y: right = +X, up = +Z, toward_viewer = -Y
        return (
            np.array([1.0, 0.0, 0.0]),
            np.array([0.0, 0.0, 1.0]),
            np.array([0.0, -1.0, 0.0]),
        )
    if view_name == "top":
        # Viewer looks from +Z down toward -Z (placed below front): right = +X, up_on_sheet = +Y, toward_viewer = +Z
        return (
            np.array([1.0, 0.0, 0.0]),
            np.array([0.0, 1.0, 0.0]),
            np.array([0.0, 0.0, 1.0]),
        )
    if view_name == "left":
        # Viewer looks from -X toward +X (placed right of front): right_on_sheet = -Y, up = +Z, toward_viewer = -X
        return (
            np.array([0.0, -1.0, 0.0]),
            np.array([0.0, 0.0, 1.0]),
            np.array([-1.0, 0.0, 0.0]),
        )
    raise ValueError(f"unsupported HLR view: {view_name!r}")


def _extract_feature_and_silhouette_edges(
    verts: np.ndarray,
    faces: np.ndarray,
    face_normals: np.ndarray,
    view_ray_toward_viewer: np.ndarray,
    *,
    crease_deg: float = 24.0,
) -> list[tuple[int, int]]:
    """Return undirected vertex pairs `(u, v)` that are boundary, sharp crease, or silhouette edges."""
    cos_thr = cos(radians(crease_deg))
    edge_faces: dict[tuple[int, int], list[int]] = defaultdict(list)
    for f_idx, (a, b, c) in enumerate(faces):
        ia, ib, ic = int(a), int(b), int(c)
        for u, v in ((ia, ib), (ib, ic), (ic, ia)):
            key = (u, v) if u < v else (v, u)
            edge_faces[key].append(f_idx)

    facing = face_normals @ view_ray_toward_viewer
    selected: list[tuple[int, int]] = []
    for key, f_list in edge_faces.items():
        if len(f_list) == 1:
            selected.append(key)
            continue
        f0, f1 = f_list[0], f_list[1]
        # Silhouette edge: one adjacent face faces viewer, the other faces away
        if (facing[f0] >= -1e-7 and facing[f1] <= 1e-7) or (facing[f0] <= 1e-7 and facing[f1] >= -1e-7):
            selected.append(key)
            continue
        # Sharp dihedral crease edge
        if float(np.dot(face_normals[f0], face_normals[f1])) < cos_thr:
            selected.append(key)
    del verts
    return selected


def _coalesce_collinear_2d(
    segs: list[tuple[float, float, float, float]], *, angle_tol_deg: float = 1.5, dist_tol: float = 0.15
) -> list[tuple[float, float, float, float]]:
    """Merge collinear touching/overlapping 2D segments into clean continuous CAD lines."""
    if not segs:
        return []
    cos_tol = cos(radians(angle_tol_deg))
    buckets: list[tuple[float, float, float, float, list[tuple[float, float]]]] = []
    for x1, y1, x2, y2 in segs:
        ln = hypot(x2 - x1, y2 - y1)
        if ln <= 0.08:
            continue
        dx, dy = (x2 - x1) / ln, (y2 - y1) / ln
        if dx < -1e-6 or (abs(dx) <= 1e-6 and dy < 0.0):
            dx, dy = -dx, -dy
        t1 = x1 * dx + y1 * dy
        t2 = x2 * dx + y2 * dy
        lo, hi = (t1, t2) if t1 <= t2 else (t2, t1)
        matched = False
        for ox, oy, odx, ody, intervals in buckets:
            if odx * dx + ody * dy >= cos_tol:
                perp = abs((x1 - ox) * (-ody) + (y1 - oy) * odx)
                if perp <= dist_tol:
                    t_shift = ox * odx + oy * ody
                    a0 = x1 * odx + y1 * ody - t_shift
                    a1 = x2 * odx + y2 * ody - t_shift
                    intervals.append((min(a0, a1), max(a0, a1)))
                    matched = True
                    break
        if not matched:
            t0 = x1 * dx + y1 * dy
            buckets.append((x1, y1, dx, dy, [(lo - t0, hi - t0)]))

    merged: list[tuple[float, float, float, float]] = []
    for ox, oy, odx, ody, intervals in buckets:
        intervals.sort(key=lambda item: item[0])
        cur_s, cur_e = intervals[0]
        for ns, ne in intervals[1:]:
            if ns <= cur_e + dist_tol:
                cur_e = max(cur_e, ne)
            else:
                if cur_e - cur_s > 0.12:
                    merged.append((ox + cur_s * odx, oy + cur_s * ody, ox + cur_e * odx, oy + cur_e * ody))
                cur_s, cur_e = ns, ne
        if cur_e - cur_s > 0.12:
            merged.append((ox + cur_s * odx, oy + cur_s * ody, ox + cur_e * odx, oy + cur_e * ody))
    return merged


def _extract_closed_circles_from_segments(
    segs: list[tuple[float, float, float, float]],
) -> tuple[list[tuple[float, float, float]], list[tuple[float, float, float, float]]]:
    """Recognize regular polygonalized circles (`>= 12` chords) and replace them with exact `(cx, cy, r)` circles."""
    if len(segs) < 12:
        return [], segs

    pt_key = lambda x, y: (int(round(x * 20.0)), int(round(y * 20.0)))
    adj: dict[tuple[int, int], list[int]] = defaultdict(list)
    for idx, (x1, y1, x2, y2) in enumerate(segs):
        adj[pt_key(x1, y1)].append(idx)
        adj[pt_key(x2, y2)].append(idx)

    used: set[int] = set()
    circles: list[tuple[float, float, float]] = []
    for start_idx in range(len(segs)):
        if start_idx in used:
            continue
        x1, y1, x2, y2 = segs[start_idx]
        k1, k2 = pt_key(x1, y1), pt_key(x2, y2)
        if len(adj[k1]) != 2 or len(adj[k2]) != 2:
            continue
        chain = [start_idx]
        pts_chain = [(x1, y1), (x2, y2)]
        cur_k = k2
        closed_ok = False
        while len(chain) < 256:
            nxts = [s_i for s_i in adj[cur_k] if s_i not in chain]
            if not nxts:
                closed_ok = cur_k == k1 and len(chain) >= 12
                break
            if len(nxts) != 1:
                break
            ni = nxts[0]
            sx1, sy1, sx2, sy2 = segs[ni]
            nk1, nk2 = pt_key(sx1, sy1), pt_key(sx2, sy2)
            if nk1 == cur_k:
                cur_k = nk2
                pts_chain.append((sx2, sy2))
            else:
                cur_k = nk1
                pts_chain.append((sx1, sy1))
            chain.append(ni)
            if cur_k == k1 and len(chain) >= 12:
                closed_ok = True
                break
        if not closed_ok:
            continue
        arr = np.asarray(pts_chain[:-1], dtype=np.float64)
        cx, cy = float(arr[:, 0].mean()), float(arr[:, 1].mean())
        radii = np.hypot(arr[:, 0] - cx, arr[:, 1] - cy)
        r_mean = float(radii.mean())
        full_360 = (
            bool(np.any(arr[:, 0] > cx + 0.35 * r_mean))
            and bool(np.any(arr[:, 0] < cx - 0.35 * r_mean))
            and bool(np.any(arr[:, 1] > cy + 0.35 * r_mean))
            and bool(np.any(arr[:, 1] < cy - 0.35 * r_mean))
        )
        if full_360 and r_mean >= 1.2 and float(np.max(np.abs(radii - r_mean))) <= max(0.25, 0.03 * r_mean):
            circles.append((round(cx, 4), round(cy, 4), round(r_mean, 4)))
            used.update(chain)

    rem = [s for idx, s in enumerate(segs) if idx not in used]
    return circles, rem


def project_mesh_view_hlr(
    mesh: SolidMesh3D,
    view_name: Literal["front", "top", "left"],
    *,
    source_id: str,
    include_hidden: bool = True,
) -> list[DrawingEntity]:
    """Project `mesh` onto `view_name` using accelerated ray-triangle Hidden-Line Removal."""
    u_ax, v_ax, w_ax = _view_basis(view_name)
    verts = mesh.vertices
    faces = mesh.faces
    fnorms = mesh.face_normals

    proj_u = verts @ u_ax
    proj_v = verts @ v_ax
    proj_w = verts @ w_ax  # larger w = closer to viewer!

    # Normalize view origin to (min_u, min_v) = (0, 0) for GB/T layout alignment
    u0 = float(proj_u.min())
    v0 = float(proj_v.min())
    pu = proj_u - u0
    pv = proj_v - v0
    u_span = max(float(pu.max()), 1.0)
    v_span = max(float(pv.max()), 1.0)

    # Keep only front-facing or silhouette occluder triangles (backfaces of a closed solid redundant)
    front_mask = (fnorms @ w_ax) >= -1e-6
    occ_faces = faces[front_mask] if np.any(front_mask) else faces
    tu = pu[occ_faces]  # (Fo, 3)
    tv = pv[occ_faces]
    tw = proj_w[occ_faces]

    # Spatial 2D bin grid over occluder triangles (`20 x 20`)
    grid_n = 20
    bins: list[list[int]] = [[] for _ in range(grid_n * grid_n)]
    tmin_u = np.clip((tu.min(axis=1) / u_span * (grid_n - 1)).astype(int), 0, grid_n - 1)
    tmax_u = np.clip((tu.max(axis=1) / u_span * (grid_n - 1)).astype(int), 0, grid_n - 1)
    tmin_v = np.clip((tv.min(axis=1) / v_span * (grid_n - 1)).astype(int), 0, grid_n - 1)
    tmax_v = np.clip((tv.max(axis=1) / v_span * (grid_n - 1)).astype(int), 0, grid_n - 1)
    for idx_t in range(occ_faces.shape[0]):
        for gx in range(int(tmin_u[idx_t]), int(tmax_u[idx_t]) + 1):
            base = gx * grid_n
            for gy in range(int(tmin_v[idx_t]), int(tmax_v[idx_t]) + 1):
                bins[base + gy].append(idx_t)
    bin_arrays = [np.asarray(b, dtype=np.int32) for b in bins]

    depth_eps = max(0.08, 1e-3 * float(proj_w.max() - proj_w.min()))

    def _is_point_occluded(qu: float, qv: float, qw: float, va: int, vb: int) -> bool:
        gx = min(grid_n - 1, max(0, int(qu / u_span * (grid_n - 1))))
        gy = min(grid_n - 1, max(0, int(qv / v_span * (grid_n - 1))))
        cand = bin_arrays[gx * grid_n + gy]
        if cand.size == 0:
            return False
        # Filter triangles whose max w is strictly in front of `qw + depth_eps` and not incident to edge `(va, vb)`
        f_cand = occ_faces[cand]
        not_incident = (
            (f_cand[:, 0] != va)
            & (f_cand[:, 1] != va)
            & (f_cand[:, 2] != va)
            & (f_cand[:, 0] != vb)
            & (f_cand[:, 1] != vb)
            & (f_cand[:, 2] != vb)
        )
        cand = cand[not_incident]
        if cand.size == 0:
            return False
        cand = cand[tw[cand].max(axis=1) > qw + depth_eps]
        if cand.size == 0:
            return False

        ax, bx, cx = tu[cand, 0], tu[cand, 1], tu[cand, 2]
        ay, by, cy = tv[cand, 0], tv[cand, 1], tv[cand, 2]
        det = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy)
        valid = np.abs(det) > 1e-10
        if not np.any(valid):
            return False
        cand = cand[valid]
        det = det[valid]
        ax, bx, cx = ax[valid], bx[valid], cx[valid]
        ay, by, cy = ay[valid], by[valid], cy[valid]

        l1 = ((by - cy) * (qu - cx) + (cx - bx) * (qv - cy)) / det
        l2 = ((cy - ay) * (qu - cx) + (ax - cx) * (qv - cy)) / det
        l3 = 1.0 - l1 - l2
        hit = (l1 >= -1e-4) & (l2 >= -1e-4) & (l3 >= -1e-4)
        if not np.any(hit):
            return False
        hit_cand = cand[hit]
        w_occ = (
            l1[hit] * tw[hit_cand, 0]
            + l2[hit] * tw[hit_cand, 1]
            + l3[hit] * tw[hit_cand, 2]
        )
        return bool(np.any(w_occ > qw + depth_eps))

    edges = _extract_feature_and_silhouette_edges(verts, faces, fnorms, w_ax)
    vis_segs: list[tuple[float, float, float, float]] = []
    hid_segs: list[tuple[float, float, float, float]] = []

    for va, vb in edges:
        ua, va_2d, wa = float(pu[va]), float(pv[va]), float(proj_w[va])
        ub, vb_2d, wb = float(pu[vb]), float(pv[vb]), float(proj_w[vb])
        len_2d = hypot(ub - ua, vb_2d - va_2d)
        if len_2d <= 0.12:
            continue
        n_sub = 1 if len_2d <= 4.0 else min(8, max(2, int(len_2d / 5.0)))
        for k in range(n_sub):
            t0 = k / n_sub
            t1 = (k + 1) / n_sub
            tm = 0.5 * (t0 + t1)
            qm_u = ua + tm * (ub - ua)
            qm_v = va_2d + tm * (vb_2d - va_2d)
            qm_w = wa + tm * (wb - wa)
            s_seg = (
                ua + t0 * (ub - ua),
                va_2d + t0 * (vb_2d - va_2d),
                ua + t1 * (ub - ua),
                va_2d + t1 * (vb_2d - va_2d),
            )
            if _is_point_occluded(qm_u, qm_v, qm_w, va, vb):
                if include_hidden:
                    hid_segs.append(s_seg)
            else:
                vis_segs.append(s_seg)

    circles_vis, rem_vis = _extract_closed_circles_from_segments(vis_segs)
    merged_vis = _coalesce_collinear_2d(rem_vis)
    merged_hid = _coalesce_collinear_2d(hid_segs) if include_hidden else []

    out_entities: list[DrawingEntity] = []
    exact_u = round(float(pu.max()), 4)
    exact_v = round(float(pv.max()), 4)

    def _clamp_uv(u_val: float, v_val: float) -> tuple[float, float]:
        cu = min(exact_u, max(0.0, round(u_val, 4)))
        cv = min(exact_v, max(0.0, round(v_val, 4)))
        # Snap silhouette vertices within 0.35 mm of mesh analytical extremum to exact extremum for GB/T 3-view parity
        if cu <= 0.35:
            cu = 0.0 if cu <= 0.02 else cu
        if exact_u - cu <= 0.02:
            cu = exact_u
        if cv <= 0.02:
            cv = 0.0
        if exact_v - cv <= 0.02:
            cv = exact_v
        return cu, cv

    for cx, cy, r in circles_vis:
        r_safe = round(min(r, cx, cy, max(0.1, exact_u - cx), max(0.1, exact_v - cy)), 4)
        out_entities.append(CircularEntity(kind="circular", layer="OUTLINE", center=(cx, cy), radius=r_safe, source_id=source_id))
    for x1, y1, x2, y2 in merged_vis:
        p_s = _clamp_uv(x1, y1)
        p_e = _clamp_uv(x2, y2)
        if hypot(p_e[0] - p_s[0], p_e[1] - p_s[1]) > 1e-4:
            out_entities.append(LineEntity(kind="line", layer="OUTLINE", start=p_s, end=p_e, source_id=source_id))
    for x1, y1, x2, y2 in merged_hid:
        if any(
            hypot(x1 - vx1, y1 - vy1) < 0.25 and hypot(x2 - vx2, y2 - vy2) < 0.25
            for vx1, vy1, vx2, vy2 in merged_vis
        ):
            continue
        p_hs = _clamp_uv(x1, y1)
        p_he = _clamp_uv(x2, y2)
        if hypot(p_he[0] - p_hs[0], p_he[1] - p_hs[1]) > 1e-4:
            out_entities.append(LineEntity(kind="line", layer="HIDDEN", start=p_hs, end=p_he, source_id=source_id))

    # Guarantee exact silhouette extremum alignment across Front / Top / Left (`长对正、高平齐、宽相等`)
    out_lines = [idx for idx, e in enumerate(out_entities) if isinstance(e, LineEntity) and e.layer == "OUTLINE"]
    if out_lines:
        cur_us = [c for idx in out_lines for c in (out_entities[idx].start[0], out_entities[idx].end[0])]  # type: ignore[union-attr]
        cur_vs = [c for idx in out_lines for c in (out_entities[idx].start[1], out_entities[idx].end[1])]  # type: ignore[union-attr]
        for idx in out_lines:
            ln = out_entities[idx]
            assert isinstance(ln, LineEntity)
            sx, sy = ln.start
            ex, ey = ln.end
            if min(cur_us) > 0.0 and abs(sx - min(cur_us)) < 1e-6:
                sx = 0.0
            if min(cur_us) > 0.0 and abs(ex - min(cur_us)) < 1e-6:
                ex = 0.0
            if max(cur_us) < exact_u and abs(sx - max(cur_us)) < 1e-6:
                sx = exact_u
            if max(cur_us) < exact_u and abs(ex - max(cur_us)) < 1e-6:
                ex = exact_u
            if min(cur_vs) > 0.0 and abs(sy - min(cur_vs)) < 1e-6:
                sy = 0.0
            if min(cur_vs) > 0.0 and abs(ey - min(cur_vs)) < 1e-6:
                ey = 0.0
            if max(cur_vs) < exact_v and abs(sy - max(cur_vs)) < 1e-6:
                sy = exact_v
            if max(cur_vs) < exact_v and abs(ey - max(cur_vs)) < 1e-6:
                ey = exact_v
            if (sx, sy) != ln.start or (ex, ey) != ln.end:
                out_entities[idx] = LineEntity(kind="line", layer="OUTLINE", start=(sx, sy), end=(ex, ey), source_id=source_id)
    return out_entities


def slice_mesh_section_front(
    mesh: SolidMesh3D,
    *,
    source_id: str,
    y_plane: float | None = None,
    half_section: bool = False,
) -> list[DrawingEntity]:
    """Slice `mesh` at `y = y_plane` (default mid-Y) and return sectioned front view with `HATCH` (`ANSI31`)."""
    verts = mesh.vertices
    faces = mesh.faces
    bmin_x, bmin_y, bmin_z, bmax_x, bmax_y, _ = mesh.actual_bbox_mm()
    yc = 0.5 * (bmin_y + bmax_y) if y_plane is None else float(y_plane)
    xc = 0.5 * (bmin_x + bmax_x)

    # Intersect triangles with plane `y = yc` (nudge slightly by 1e-5 to avoid exact vertex degeneracy)
    y_cut = yc + 1.3e-5
    raw_cut_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for a, b, c in faces:
        tri = verts[[int(a), int(b), int(c)]]
        dy = tri[:, 1] - y_cut
        if (dy[0] > 0 and dy[1] > 0 and dy[2] > 0) or (dy[0] < 0 and dy[1] < 0 and dy[2] < 0):
            continue
        cross_pts: list[tuple[float, float]] = []
        for i0, i1 in ((0, 1), (1, 2), (2, 0)):
            if (dy[i0] < 0.0 <= dy[i1]) or (dy[i1] < 0.0 <= dy[i0]):
                denom = dy[i1] - dy[i0]
                t = 0.5 if abs(denom) < 1e-12 else -dy[i0] / denom
                px = float(tri[i0, 0] + t * (tri[i1, 0] - tri[i0, 0])) - bmin_x
                pz = float(tri[i0, 2] + t * (tri[i1, 2] - tri[i0, 2])) - bmin_z
                if not half_section or px >= (xc - bmin_x) - 1e-4:
                    cross_pts.append((px, pz))
        if len(cross_pts) == 2 and hypot(cross_pts[0][0] - cross_pts[1][0], cross_pts[0][1] - cross_pts[1][1]) > 1e-4:
            raw_cut_segs.append((cross_pts[0], cross_pts[1]))

    # Chain cut segments into closed 2D loops for `HatchEntity`
    qkey = lambda pt: (int(round(pt[0] * 200.0)), int(round(pt[1] * 200.0)))
    pt_by_k: dict[tuple[int, int], tuple[float, float]] = {}
    adj: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
    for p0, p1 in raw_cut_segs:
        k0, k1 = qkey(p0), qkey(p1)
        if k0 != k1:
            pt_by_k[k0] = p0
            pt_by_k[k1] = p1
            adj[k0].append(k1)
            adj[k1].append(k0)

    visited_edges: set[tuple[tuple[int, int], tuple[int, int]]] = set()
    loops: list[list[tuple[float, float]]] = []
    for start_k in list(adj.keys()):
        for nxt_k in adj[start_k]:
            ek = (start_k, nxt_k) if start_k < nxt_k else (nxt_k, start_k)
            if ek in visited_edges:
                continue
            loop_ks = [start_k, nxt_k]
            visited_edges.add(ek)
            prev_k, cur_k = start_k, nxt_k
            guard = 0
            while cur_k != start_k and guard < 4000:
                guard += 1
                cands = [cand for cand in adj[cur_k] if cand != prev_k]
                unvis = [
                    cand
                    for cand in cands
                    if ((cur_k, cand) if cur_k < cand else (cand, cur_k)) not in visited_edges
                ]
                if not unvis:
                    if start_k in adj[cur_k] and len(loop_ks) >= 3:
                        cur_k = start_k
                    break
                chosen = unvis[0]
                ek2 = (cur_k, chosen) if cur_k < chosen else (chosen, cur_k)
                visited_edges.add(ek2)
                prev_k, cur_k = cur_k, chosen
                loop_ks.append(cur_k)
            if cur_k == start_k and len(loop_ks) >= 4:
                loops.append([(round(pt_by_k[k][0], 4), round(pt_by_k[k][1], 4)) for k in loop_ks[:-1]])

    # Background visible edges from back half (`y >= yc`) so bore back-walls render cleanly
    base_front = project_mesh_view_hlr(mesh, "front", source_id=source_id, include_hidden=half_section)
    out: list[DrawingEntity] = []
    for ent in base_front:
        if not half_section and getattr(ent, "layer", "") == "HIDDEN":
            continue
        out.append(ent)

    if loops:
        # Sort largest area loop as `outer_loop` and enclosed loops as `inner_loops`
        loops.sort(
            key=lambda lp: abs(
                sum(lp[i][0] * lp[(i + 1) % len(lp)][1] - lp[(i + 1) % len(lp)][0] * lp[i][1] for i in range(len(lp)))
            ),
            reverse=True,
        )
        for lp in loops:
            for a_pt, b_pt in zip(lp, lp[1:] + [lp[0]]):
                if hypot(b_pt[0] - a_pt[0], b_pt[1] - a_pt[1]) > 0.12:
                    out.append(LineEntity(kind="line", layer="OUTLINE", start=a_pt, end=b_pt, source_id=source_id))
            out.append(HatchEntity(kind="hatch", layer="HATCH", boundary=lp, pattern="ANSI31", source_id=source_id))
    return out


def build_hlr_multi_view_entities(
    mesh: SolidMesh3D,
    *,
    source_id: str,
    views: tuple[str, ...] = ("front", "top", "left"),
    section_mode: Literal["none", "full", "half"] = "none",
) -> tuple[list[str], list[DrawingEntity], dict[str, list[int]], list[dict[str, Any]]]:
    """Project `mesh` into 2D `entities`, `view_entity_indices`, and overall bounding-box `dimensions`."""
    all_entities: list[DrawingEntity] = []
    view_indices: dict[str, list[int]] = {}
    dims: list[dict[str, Any]] = []

    for vw in views:
        if vw == "front" and section_mode in {"full", "half"}:
            vw_ents = slice_mesh_section_front(mesh, source_id=source_id, half_section=(section_mode == "half"))
        else:
            vw_ents = project_mesh_view_hlr(mesh, vw, source_id=source_id, include_hidden=True)  # type: ignore[arg-type]
        idxs: list[int] = []
        for e in vw_ents:
            idxs.append(len(all_entities))
            all_entities.append(e)
        view_indices[vw] = idxs

    # Attach overall bounding dimensions (width, height, depth, plus largest circular diameter if present)
    bmin_x, bmin_y, bmin_z, bmax_x, bmax_y, bmax_z = mesh.actual_bbox_mm()
    span_x = round(bmax_x - bmin_x, 2)
    span_y = round(bmax_y - bmin_y, 2)
    span_z = round(bmax_z - bmin_z, 2)

    if "front" in view_indices:
        if span_x > 0.5:
            dims.append(
                {
                    "kind": "linear",
                    "value": span_x,
                    "source_id": source_id,
                    "owner_view": "front",
                    "orientation": "horizontal",
                }
            )
        if span_z > 0.5:
            dims.append(
                {
                    "kind": "linear",
                    "value": span_z,
                    "source_id": source_id,
                    "owner_view": "front",
                    "orientation": "vertical",
                }
            )
    if "left" in view_indices and span_y > 0.5:
        dims.append(
            {
                "kind": "linear",
                "value": span_y,
                "source_id": source_id,
                "owner_view": "left",
                "orientation": "horizontal",
            }
        )

    for idx, ent in enumerate(all_entities):
        if isinstance(ent, CircularEntity):
            owner_vw = next((vw for vw, idxs in view_indices.items() if idx in idxs), "front")
            dims.append(
                {
                    "kind": "diameter",
                    "value": round(2.0 * ent.radius, 2),
                    "source_id": source_id,
                    "owner_view": owner_vw,
                    "target_entity_index": idx,
                    "orientation": "diameter",
                }
            )
            break

    return list(views), all_entities, view_indices, dims


def project_external_3d_file_to_2d(
    input_3d_path: Path | str,
    output_dir: Path | str,
    *,
    project_name: str | None = None,
    drawing_number: str = "HLR-01",
    views: tuple[str, ...] = ("front", "top", "left"),
    section_mode: Literal["none", "full", "half"] = "none",
    sheet_size: Literal["A0", "A1", "A2", "A3", "A4"] = "A3",
    scale: str = "auto",
) -> dict[str, Any]:
    """Load an arbitrary `.step`/`.stl`/`.glb` 3D model, run HLR + optional sectioning, and emit GB/T 2D DXF/SVG/PNG."""
    from cad_skill_core.pipeline import PipelineOptions, run_task
    from cad_skill_core.web_assets import resolve_knowledge_dir

    src_p = Path(input_3d_path).expanduser().resolve(strict=True)
    out_p = Path(output_dir).expanduser().resolve()
    out_p.mkdir(parents=True, exist_ok=True)

    mesh = load_3d_mesh_from_file(src_p)
    sid = "hlr-3d-src"
    vw_list, entities, view_indices, dims = build_hlr_multi_view_entities(
        mesh, source_id=sid, views=views, section_mode=section_mode
    )

    spec_2d = DrawingSpec.model_validate(
        {
            "schema_version": "1.0",
            "project": {
                "name": project_name or src_p.stem,
                "drawing_number": drawing_number,
                "drawing_type": "part",
            },
            "standard": {"family": "GB/T", "units": "mm", "projection": "first-angle"},
            "sheet": {
                "size": sheet_size,
                "orientation": "landscape",
                "scale": "1:1" if scale == "auto" else scale,
                "title_block_language": "zh",
            },
            "requirements": {
                "material": None,
                "views": vw_list,
                "technical_notes": [{"text": f"由三维模型 {src_p.name} 自动消隐投影生成", "source_id": sid}],
            },
            "geometry": {
                "parameters": {
                    "projected_from_3d_file": src_p.name,
                    "section_mode": section_mode,
                },
                "entities": [e.model_dump(mode="json") for e in entities],
                "view_entity_indices": view_indices,
            },
            "dimensions": dims,
            "annotations": [],
            "parts_list": [],
            "provenance": [{"id": sid, "file": src_p.name, "locator": "3D-BRep/Mesh", "confidence": 1.0}],
            "validation": {
                "missing": [],
                "conflicts": [],
                "assumptions": [],
            },
        }
    )

    standard = load_standard(resolve_knowledge_dir() / "standards" / "gb-mechanical.yaml")
    try:
        plan_layout(spec_2d, standard)
    except LayoutOverflowError as err:
        if ":" in err.suggested_scale:
            spec_2d.sheet.scale = err.suggested_scale

    task_dir = out_p / "hlr_task"
    (task_dir / "input").mkdir(parents=True, exist_ok=True)
    (task_dir / "work").mkdir(parents=True, exist_ok=True)
    spec_json = task_dir / "work" / "drawing-spec.json"
    spec_json.write_text(spec_2d.model_dump_json(indent=2), encoding="utf-8")

    task_res = run_task(task_dir, PipelineOptions(run_autocad=False))
    dxf_out = out_p / "projected_2d.dxf"
    svg_out = out_p / "projected_2d.svg"
    png_out = out_p / "projected_2d.png"
    for src_art, dst_art in (
        (task_dir / "output" / "drawing.dxf", dxf_out),
        (task_dir / "output" / "drawing.svg", svg_out),
        (task_dir / "output" / "drawing.png", png_out),
    ):
        if src_art.is_file():
            dst_art.write_bytes(src_art.read_bytes())

    return {
        "status": "passed" if dxf_out.is_file() else "failed",
        "task_status": task_res.status,
        "source_3d_path": str(src_p),
        "section_mode": section_mode,
        "views": vw_list,
        "scale": spec_2d.sheet.scale,
        "entity_count": len(entities),
        "visible_outline_count": sum(1 for e in entities if getattr(e, "layer", "") == "OUTLINE"),
        "hidden_edge_count": sum(1 for e in entities if getattr(e, "layer", "") == "HIDDEN"),
        "hatch_count": sum(1 for e in entities if getattr(e, "layer", "") == "HATCH"),
        "dxf_path": str(dxf_out),
        "svg_path": str(svg_out),
        "png_path": str(png_out),
    }
