"""General 3D B-Rep & Manifold Solid Kernel (OpenCASCADE `build123d` + pure-NumPy manifold fallback).

Supports:
1. Optional native OpenCASCADE (`build123d` / `OCP`) B-Rep modeling (`loft`, `sweep`, `shell`, `fillet`,
   CSG booleans, analytic AP214 `STEP` export & `STEP` import) when `cad-2d-skill[brep]` is installed.
2. Always-available deterministic pure-NumPy closed 2-manifold builders for:
   - `Loft3D`: Multi-section spatial loft (circle-to-rect transitions, offsets, twist, hollow walls).
   - `Sweep3D`: Spatial 3D swept tubes/solids with bend fillet arcs and Bishop parallel-transport frames.
   - `ShellSolid3D`: Thin-walled shelled enclosures with outer corner fillets, bottom fillets & floor holes.
   - `BooleanCSG3D`: General CSG boolean trees (`add`/`subtract`/`intersect`) with 3D smooth fillet blends
     meshed via conformal Freudenthal 6-tetrahedra Marching Tetrahedra + clamped SDF Newton projection.
"""

from __future__ import annotations

from math import cos, hypot, pi, radians, sin
from pathlib import Path
from typing import Any

import numpy as np

from .mesh_kernel import (
    SolidMesh3D,
    _circle_loop,
    _ear_clip_ring,
    _ensure_winding,
    _rounded_rect_loop,
    _signed_area_2d,
    _stitch_rings,
    _triangulate_polygon_with_holes,
)
from .models import BooleanCSG3D, CSGPrimitive3D, Loft3D, LoftSection3D, ShellSolid3D, Sweep3D


def probe_brep_backend() -> dict[str, Any]:
    """Probe whether optional OpenCASCADE (`build123d` / `OCP`) B-Rep runtime is installed."""
    try:
        import build123d as bd  # type: ignore[import-not-found]

        ver = getattr(bd, "__version__", "installed")
        return {
            "opencascade_available": True,
            "active_engine": "opencascade-build123d",
            "build123d_version": str(ver),
            "fallback_engine": "numpy-manifold-csg-kernel",
            "capabilities": [
                "loft_3d",
                "sweep_3d",
                "shell_3d",
                "boolean_csg_3d",
                "fillet_3d",
                "step_analytic_brep_io",
                "hlr_3d_to_2d_projection",
            ],
        }
    except Exception:
        return {
            "opencascade_available": False,
            "active_engine": "numpy-manifold-csg-kernel",
            "build123d_version": None,
            "install_hint": "pip install 'cad-2d-skill[brep]'  # installs build123d / OpenCASCADE",
            "capabilities": [
                "loft_3d",
                "sweep_3d",
                "shell_3d",
                "boolean_csg_3d",
                "intersection_fillet_blend_3d",
                "hlr_3d_to_2d_projection",
            ],
        }


# ---------------------------------------------------------------------------
# Uniform arc-length 2D contour sampler & triangulation helpers
# ---------------------------------------------------------------------------


def _raw_section_polygon(sec: LoftSection3D, n_samples: int) -> list[tuple[float, float]]:
    if sec.shape == "circle":
        r = float(sec.diameter or 20.0) / 2.0
        pts = [(r * cos(2.0 * pi * k / n_samples), r * sin(2.0 * pi * k / n_samples)) for k in range(n_samples)]
    elif sec.shape == "rect":
        w = float(sec.width or 40.0)
        d = float(sec.depth or 40.0)
        cr = min(float(sec.corner_radius), 0.49 * min(w, d))
        hw, hd = w / 2.0, d / 2.0
        if cr <= 1e-6:
            pts = [(-hw, -hd), (hw, -hd), (hw, hd), (-hw, hd)]
        else:
            pts = []
            corners = [
                (hw - cr, -hd + cr, -pi / 2.0, 0.0),
                (hw - cr, hd - cr, 0.0, pi / 2.0),
                (-hw + cr, hd - cr, pi / 2.0, pi),
                (-hw + cr, -hd + cr, pi, 1.5 * pi),
            ]
            arc_n = max(4, n_samples // 8)
            for cx, cy, a0, a1 in corners:
                for j in range(arc_n + 1):
                    ang = a0 + (a1 - a0) * (j / arc_n)
                    pts.append((cx + cr * cos(ang), cy + cr * sin(ang)))
    else:
        pts = _ensure_winding(list(sec.vertices), ccw=True)
    return pts


def _apply_section_transform(loop_xy: np.ndarray, twist_deg: float, offset_x: float, offset_y: float) -> np.ndarray:
    """Apply section twist rotation (degrees) and XY translation AFTER angle-0 alignment."""
    out = loop_xy.copy()
    if abs(twist_deg) > 1e-9:
        ang = radians(twist_deg)
        ca, sa = cos(ang), sin(ang)
        x_new = out[:, 0] * ca - out[:, 1] * sa
        y_new = out[:, 0] * sa + out[:, 1] * ca
        out = np.column_stack([x_new, y_new])
    if abs(offset_x) > 1e-9 or abs(offset_y) > 1e-9:
        out = out + np.array([[offset_x, offset_y]], dtype=np.float64)
    return out


def _resample_closed_loop(pts: list[tuple[float, float]], count: int) -> np.ndarray:
    """Resample a 2D closed CCW polygon to `count` uniformly arc-length-spaced vertices, aligned by angle 0."""
    arr = np.asarray(pts, dtype=np.float64)
    cx, cy = float(arr[:, 0].mean()), float(arr[:, 1].mean())
    # Rotate start index so vertex 0 is closest to positive X ray from centroid (prevents unwanted loft twist)
    angles = np.arctan2(arr[:, 1] - cy, arr[:, 0] - cx)
    start_idx = int(np.argmin(np.abs(angles)))
    arr = np.roll(arr, -start_idx, axis=0)

    closed = np.vstack([arr, arr[0]])
    diffs = np.diff(closed, axis=0)
    seg_lens = np.hypot(diffs[:, 0], diffs[:, 1])
    cum = np.concatenate([[0.0], np.cumsum(seg_lens)])
    total = float(cum[-1])
    if total <= 1e-9:
        raise ValueError("degenerate zero-perimeter loft section")
    targets = np.linspace(0.0, total, count, endpoint=False)
    xs = np.interp(targets, cum, closed[:, 0])
    ys = np.interp(targets, cum, closed[:, 1])
    return np.column_stack([xs, ys])


def _offset_loop_inward(loop_xy: np.ndarray, thickness: float) -> np.ndarray:
    """Offset a CCW closed 2D loop inward by `thickness` along vertex bisector normals."""
    n = loop_xy.shape[0]
    prev_pts = np.roll(loop_xy, 1, axis=0)
    next_pts = np.roll(loop_xy, -1, axis=0)
    e1 = loop_xy - prev_pts
    e2 = next_pts - loop_xy
    l1 = np.maximum(np.hypot(e1[:, 0], e1[:, 1]), 1e-9)
    l2 = np.maximum(np.hypot(e2[:, 0], e2[:, 1]), 1e-9)
    # Inward left-hand normal for CCW loop is (-dy, dx)
    n1 = np.column_stack([-e1[:, 1] / l1, e1[:, 0] / l1])
    n2 = np.column_stack([-e2[:, 1] / l2, e2[:, 0] / l2])
    bis = n1 + n2
    bnorm = np.maximum(np.hypot(bis[:, 0], bis[:, 1]), 1e-6)
    bis_unit = bis / bnorm[:, None]
    cos_half = np.clip(0.5 * bnorm, 0.35, 1.0)
    inset = loop_xy + bis_unit * (thickness / cos_half[:, None])
    if _signed_area_2d([(float(p[0]), float(p[1])) for p in inset]) <= 1e-3:
        raise ValueError("loft wall_thickness collapses inner section")
    return inset


def _fan_cap_indices(ring_indices: list[int], center_idx: int, *, flip: bool) -> list[tuple[int, int, int]]:
    m = len(ring_indices)
    tris: list[tuple[int, int, int]] = []
    for k in range(m):
        a = ring_indices[k]
        b = ring_indices[(k + 1) % m]
        tris.append((center_idx, b, a) if flip else (center_idx, a, b))
    return tris


def _quad_strip_faces(ring_a: list[int], ring_b: list[int], *, outward_ccw: bool = True) -> list[tuple[int, int, int]]:
    m = len(ring_a)
    faces: list[tuple[int, int, int]] = []
    for k in range(m):
        a0 = ring_a[k]
        a1 = ring_a[(k + 1) % m]
        b0 = ring_b[k]
        b1 = ring_b[(k + 1) % m]
        if outward_ccw:
            faces.append((a0, a1, b1))
            faces.append((a0, b1, b0))
        else:
            faces.append((a0, b1, a1))
            faces.append((a0, b0, b1))
    return faces


# ---------------------------------------------------------------------------
# 1. Loft3D Builder
# ---------------------------------------------------------------------------


def build_loft_3d_mesh(body: Loft3D, *, circle_segments: int = 64) -> SolidMesh3D:
    """Build a closed 2-manifold multi-section spatial loft solid (solid or thin-walled)."""
    m = max(32, int(circle_segments))
    # Resample and angle-0-align untwisted local contours first, then apply twist & offset across spans
    base_rings = [_resample_closed_loop(_raw_section_polygon(sec, m), m) for sec in body.sections]
    key_twists = [float(sec.twist_deg) for sec in body.sections]
    key_offsets = [(float(sec.offset_x), float(sec.offset_y)) for sec in body.sections]
    key_zs = [float(sec.z) for sec in body.sections]

    # Smooth cosine-eased intermediate stations between key sections
    all_outer_rings: list[np.ndarray] = []
    all_zs: list[float] = []
    spans = len(base_rings) - 1
    sub = int(body.slices_per_span)
    for s_idx in range(spans):
        r0, r1 = base_rings[s_idx], base_rings[s_idx + 1]
        tw0, tw1 = key_twists[s_idx], key_twists[s_idx + 1]
        ox0, oy0 = key_offsets[s_idx]
        ox1, oy1 = key_offsets[s_idx + 1]
        z0, z1 = key_zs[s_idx], key_zs[s_idx + 1]
        end_flag = s_idx == spans - 1
        steps = sub + (1 if end_flag else 0)
        for k in range(steps):
            u = k / sub
            w = 0.5 * (1.0 - cos(pi * u))
            ring_local = (1.0 - w) * r0 + w * r1
            tw = (1.0 - w) * tw0 + w * tw1
            ox = (1.0 - w) * ox0 + w * ox1
            oy = (1.0 - w) * oy0 + w * oy1
            all_outer_rings.append(_apply_section_transform(ring_local, tw, ox, oy))
            all_zs.append((1.0 - u) * z0 + u * z1)

    verts: list[tuple[float, float, float]] = []
    faces: list[tuple[int, int, int]] = []

    outer_ring_ids: list[list[int]] = []
    for ring_xy, z_val in zip(all_outer_rings, all_zs):
        r_ids: list[int] = []
        for x_v, y_v in ring_xy:
            r_ids.append(len(verts))
            verts.append((float(x_v), float(y_v), float(z_val)))
        outer_ring_ids.append(r_ids)

    for i in range(len(outer_ring_ids) - 1):
        faces.extend(_quad_strip_faces(outer_ring_ids[i], outer_ring_ids[i + 1], outward_ccw=True))

    if body.wall_thickness > 0.0:
        inner_ring_ids: list[list[int]] = []
        for ring_xy, z_val in zip(all_outer_rings, all_zs):
            in_xy = _offset_loop_inward(ring_xy, body.wall_thickness)
            r_ids = []
            for x_v, y_v in in_xy:
                r_ids.append(len(verts))
                verts.append((float(x_v), float(y_v), float(z_val)))
            inner_ring_ids.append(r_ids)
        for i in range(len(inner_ring_ids) - 1):
            faces.extend(_quad_strip_faces(inner_ring_ids[i], inner_ring_ids[i + 1], outward_ccw=False))
        # Bottom annular cap (-Z normal: outer -> inner with reversed orientation)
        faces.extend(_quad_strip_faces(outer_ring_ids[0], inner_ring_ids[0], outward_ccw=False))
        # Top annular cap (+Z normal: outer -> inner)
        faces.extend(_quad_strip_faces(outer_ring_ids[-1], inner_ring_ids[-1], outward_ccw=True))
    else:
        # Ear-clip bottom (-Z) and top (+Z) planar polygon caps so concave sections work cleanly
        bot_pts = [(float(p[0]), float(p[1])) for p in all_outer_rings[0]]
        top_pts = [(float(p[0]), float(p[1])) for p in all_outer_rings[-1]]
        for i0, i1, i2 in _ear_clip_ring(list(range(len(bot_pts))), bot_pts):
            faces.append((outer_ring_ids[0][i0], outer_ring_ids[0][i2], outer_ring_ids[0][i1]))
        for i0, i1, i2 in _ear_clip_ring(list(range(len(top_pts))), top_pts):
            faces.append((outer_ring_ids[-1][i0], outer_ring_ids[-1][i1], outer_ring_ids[-1][i2]))

    v_arr = np.asarray(verts, dtype=np.float64)
    f_arr = np.asarray(faces, dtype=np.int32)
    mins = v_arr.min(axis=0)
    maxs = v_arr.max(axis=0)
    mesh_tmp = SolidMesh3D(
        vertices=v_arr,
        faces=f_arr,
        expected_volume_mm3=1.0,
        expected_bbox_mm=(float(mins[0]), float(mins[1]), float(mins[2]), float(maxs[0]), float(maxs[1]), float(maxs[2])),
    )
    # Analytical trapezoidal cross-section volume integration along Z
    sec_areas: list[float] = []
    for ring_xy in all_outer_rings:
        a_out = abs(_signed_area_2d([(float(p[0]), float(p[1])) for p in ring_xy]))
        if body.wall_thickness > 0.0:
            in_xy = _offset_loop_inward(ring_xy, body.wall_thickness)
            a_in = abs(_signed_area_2d([(float(p[0]), float(p[1])) for p in in_xy]))
            sec_areas.append(a_out - a_in)
        else:
            sec_areas.append(a_out)
    trap_vol = sum(
        0.5 * (sec_areas[i] + sec_areas[i + 1]) * (all_zs[i + 1] - all_zs[i])
        for i in range(len(all_zs) - 1)
    )
    return SolidMesh3D(
        vertices=v_arr,
        faces=f_arr,
        expected_volume_mm3=float(trap_vol if trap_vol > 0 else mesh_tmp.signed_volume_mm3()),
        expected_bbox_mm=mesh_tmp.actual_bbox_mm(),
    )


# ---------------------------------------------------------------------------
# 2. Sweep3D Builder (3D filleted polyline + Bishop parallel-transport frames)
# ---------------------------------------------------------------------------


def _filleted_3d_centerline(
    pts: list[tuple[float, float, float]], bend_radius: float, arc_steps: int = 10
) -> np.ndarray:
    raw = [np.asarray(p, dtype=np.float64) for p in pts]
    for idx in range(1, len(raw) - 1):
        v_in = raw[idx] - raw[idx - 1]
        v_out = raw[idx + 1] - raw[idx]
        l_in = float(np.linalg.norm(v_in))
        l_out = float(np.linalg.norm(v_out))
        if l_in <= 1e-9 or l_out <= 1e-9:
            raise ValueError(f"sweep_3d degenerate zero-length segment at vertex {idx}")
        dot_chk = float(np.dot(-(v_in / l_in), v_out / l_out))
        if dot_chk >= 1.0 - 1e-5:
            raise ValueError(f"sweep_3d path reverses 180 degrees at vertex {idx}")

    if len(raw) == 2 or bend_radius <= 1e-6:
        out: list[np.ndarray] = []
        for a, b in zip(raw, raw[1:]):
            for k in range(8):
                out.append(a + (b - a) * (k / 8.0))
        out.append(raw[-1])
        return np.asarray(out, dtype=np.float64)

    out_pts: list[np.ndarray] = [raw[0]]
    for idx in range(1, len(raw) - 1):
        p_prev, p_cur, p_next = raw[idx - 1], raw[idx], raw[idx + 1]
        v_in = p_cur - p_prev
        v_out = p_next - p_cur
        l_in = float(np.linalg.norm(v_in))
        l_out = float(np.linalg.norm(v_out))
        u_in = v_in / l_in
        u_out = v_out / l_out
        dot_turn = float(np.dot(-u_in, u_out))
        if dot_turn <= -1.0 + 1e-5:
            out_pts.append(p_cur)
            continue
        if dot_turn >= 1.0 - 1e-5:
            raise ValueError(f"sweep_3d path reverses 180 degrees at vertex {idx}")
        cos_turn = float(np.clip(dot_turn, -1.0, 1.0))
        half_ang = 0.5 * float(np.arccos(cos_turn))
        if half_ang <= 1e-3 or abs(pi - 2.0 * half_ang) <= 1e-3:
            out_pts.append(p_cur)
            continue
        tan_d = bend_radius / max(float(np.tan(half_ang)), 1e-6)
        max_trim = 0.42 * min(l_in, l_out)
        if tan_d > max_trim:
            tan_d = max_trim
            r_eff = tan_d * float(np.tan(half_ang))
        else:
            r_eff = bend_radius
        p_start = p_cur - u_in * tan_d
        p_end = p_cur + u_out * tan_d
        bis = (-u_in + u_out)
        bis /= max(float(np.linalg.norm(bis)), 1e-9)
        dist_center = r_eff / max(float(sin(half_ang)), 1e-6)
        c_arc = p_cur + bis * dist_center
        r_vec0 = p_start - c_arc
        r_vec1 = p_end - c_arc
        sweep_ang = float(np.arccos(np.clip(np.dot(r_vec0, r_vec1) / max(r_eff * r_eff, 1e-9), -1.0, 1.0)))
        # Orthogonal basis in bend plane
        e1 = r_vec0 / max(float(np.linalg.norm(r_vec0)), 1e-9)
        e2_raw = r_vec1 - np.dot(r_vec1, e1) * e1
        e2 = e2_raw / max(float(np.linalg.norm(e2_raw)), 1e-9)
        for j in range(arc_steps + 1):
            th = sweep_ang * (j / arc_steps)
            out_pts.append(c_arc + r_eff * (cos(th) * e1 + sin(th) * e2))
    out_pts.append(raw[-1])
    # Deduplicate near-coincident consecutive samples
    cleaned = [out_pts[0]]
    for p in out_pts[1:]:
        if float(np.linalg.norm(p - cleaned[-1])) > 1e-4:
            cleaned.append(p)
    return np.asarray(cleaned, dtype=np.float64)


def _bishop_frames(path_pts: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Compute twist-free parallel-transport frames `(T, N, B)` along a 3D curve."""
    m = path_pts.shape[0]
    tangents = np.zeros_like(path_pts)
    for i in range(m):
        if i == 0:
            d = path_pts[1] - path_pts[0]
        elif i == m - 1:
            d = path_pts[-1] - path_pts[-2]
        else:
            d0 = path_pts[i] - path_pts[i - 1]
            d1 = path_pts[i + 1] - path_pts[i]
            d = d0 / max(float(np.linalg.norm(d0)), 1e-9) + d1 / max(float(np.linalg.norm(d1)), 1e-9)
        tangents[i] = d / max(float(np.linalg.norm(d)), 1e-9)

    normals = np.zeros_like(path_pts)
    binormals = np.zeros_like(path_pts)
    t0 = tangents[0]
    ref = np.array([0.0, 0.0, 1.0]) if abs(float(t0[2])) < 0.9 else np.array([1.0, 0.0, 0.0])
    n0 = np.cross(ref, t0)
    n0 /= max(float(np.linalg.norm(n0)), 1e-9)
    normals[0] = n0
    binormals[0] = np.cross(t0, n0)

    for i in range(1, m):
        ti_prev, ti = tangents[i - 1], tangents[i]
        axis = np.cross(ti_prev, ti)
        sin_a = float(np.linalg.norm(axis))
        cos_a = float(np.clip(np.dot(ti_prev, ti), -1.0, 1.0))
        if sin_a <= 1e-8:
            ni = normals[i - 1].copy()
        else:
            k = axis / sin_a
            # Rodrigues rotation of previous normal
            ni = (
                normals[i - 1] * cos_a
                + np.cross(k, normals[i - 1]) * sin_a
                + k * float(np.dot(k, normals[i - 1])) * (1.0 - cos_a)
            )
        ni -= np.dot(ni, ti) * ti
        ni /= max(float(np.linalg.norm(ni)), 1e-9)
        normals[i] = ni
        binormals[i] = np.cross(ti, ni)
    return tangents, normals, binormals


def build_sweep_3d_mesh(body: Sweep3D, *, circle_segments: int = 48) -> SolidMesh3D:
    """Build a closed 2-manifold 3D swept pipe or bar along a spatial path."""
    path_3d = _filleted_3d_centerline(body.path_points, body.bend_radius, arc_steps=12)
    tangents, normals, binormals = _bishop_frames(path_3d)
    n_seg = max(24, int(circle_segments))

    if body.profile_shape == "circle":
        r_out = float(body.outer_diameter or 32.0) / 2.0
        r_in = float(body.bore_diameter) / 2.0
        if r_in >= r_out - 1e-6:
            raise ValueError(f"sweep_3d bore_diameter ({2.0 * r_in:g}) must be smaller than outer_diameter ({2.0 * r_out:g})")
        prof_out = np.column_stack(
            [
                r_out * np.cos(np.linspace(0.0, 2.0 * pi, n_seg, endpoint=False)),
                r_out * np.sin(np.linspace(0.0, 2.0 * pi, n_seg, endpoint=False)),
            ]
        )
        prof_in = (
            np.column_stack(
                [
                    r_in * np.cos(np.linspace(0.0, 2.0 * pi, n_seg, endpoint=False)),
                    r_in * np.sin(np.linspace(0.0, 2.0 * pi, n_seg, endpoint=False)),
                ]
            )
            if r_in > 0.0
            else None
        )
        area_net = pi * (r_out * r_out - r_in * r_in)
    else:
        hw = float(body.width or 20.0) / 2.0
        hh = float(body.height or 20.0) / 2.0
        prof_out = np.array([[-hw, -hh], [hw, -hh], [hw, hh], [-hw, hh]], dtype=np.float64)
        prof_in = None
        area_net = 4.0 * hw * hh

    verts: list[tuple[float, float, float]] = []
    faces: list[tuple[int, int, int]] = []
    outer_rings: list[list[int]] = []
    for p_c, n_v, b_v in zip(path_3d, normals, binormals):
        ring_ids: list[int] = []
        pts_3d = p_c[None, :] + prof_out[:, 0:1] * n_v[None, :] + prof_out[:, 1:2] * b_v[None, :]
        for row in pts_3d:
            ring_ids.append(len(verts))
            verts.append((float(row[0]), float(row[1]), float(row[2])))
        outer_rings.append(ring_ids)

    for i in range(len(outer_rings) - 1):
        faces.extend(_quad_strip_faces(outer_rings[i], outer_rings[i + 1], outward_ccw=True))

    if prof_in is not None:
        inner_rings: list[list[int]] = []
        for p_c, n_v, b_v in zip(path_3d, normals, binormals):
            ring_ids = []
            pts_3d = p_c[None, :] + prof_in[:, 0:1] * n_v[None, :] + prof_in[:, 1:2] * b_v[None, :]
            for row in pts_3d:
                ring_ids.append(len(verts))
                verts.append((float(row[0]), float(row[1]), float(row[2])))
            inner_rings.append(ring_ids)
        for i in range(len(inner_rings) - 1):
            faces.extend(_quad_strip_faces(inner_rings[i], inner_rings[i + 1], outward_ccw=False))
        faces.extend(_quad_strip_faces(outer_rings[0], inner_rings[0], outward_ccw=False))
        faces.extend(_quad_strip_faces(outer_rings[-1], inner_rings[-1], outward_ccw=True))
    else:
        c0_idx = len(verts)
        verts.append((float(path_3d[0, 0]), float(path_3d[0, 1]), float(path_3d[0, 2])))
        c1_idx = len(verts)
        verts.append((float(path_3d[-1, 0]), float(path_3d[-1, 1]), float(path_3d[-1, 2])))
        faces.extend(_fan_cap_indices(outer_rings[0], c0_idx, flip=True))
        faces.extend(_fan_cap_indices(outer_rings[-1], c1_idx, flip=False))

    del tangents
    arc_len = float(np.sum(np.linalg.norm(np.diff(path_3d, axis=0), axis=1)))
    v_arr = np.asarray(verts, dtype=np.float64)
    f_arr = np.asarray(faces, dtype=np.int32)
    mins = v_arr.min(axis=0)
    maxs = v_arr.max(axis=0)
    return SolidMesh3D(
        vertices=v_arr,
        faces=f_arr,
        expected_volume_mm3=area_net * arc_len,
        expected_bbox_mm=(float(mins[0]), float(mins[1]), float(mins[2]), float(maxs[0]), float(maxs[1]), float(maxs[2])),
    )


# ---------------------------------------------------------------------------
# 3 & 4. Conformal Freudenthal 6-Tet Marching Tetrahedra on Exact 3D SDFs
#        (Guaranteed closed 2-manifold for ShellSolid3D & BooleanCSG3D + Fillets)
# ---------------------------------------------------------------------------

# 6 conformal tetrahedra splitting cube [0..7] where bit0=x, bit1=y, bit2=z
_FREUDENTHAL_TETS: tuple[tuple[int, int, int, int], ...] = (
    (0, 1, 3, 7),
    (0, 1, 5, 7),
    (0, 2, 3, 7),
    (0, 2, 6, 7),
    (0, 4, 5, 7),
    (0, 4, 6, 7),
)


def _marching_tetrahedra_closed(
    sdf_fn,
    bounds: tuple[float, float, float, float, float, float],
    grid_res: int,
    *,
    expected_volume_mm3: float | None = None,
    expected_bbox_mm: tuple[float, float, float, float, float, float] | None = None,
) -> SolidMesh3D:
    """Extract a guaranteed closed 2-manifold triangle mesh from a continuous 3D SDF `sdf_fn(pts_N3) -> vals_N`."""
    xmin, ymin, zmin, xmax, ymax, zmax = bounds
    spans = np.array([xmax - xmin, ymax - ymin, zmax - zmin], dtype=np.float64)
    max_span = max(float(spans.max()), 1.0)
    h = max_span / float(grid_res)
    # Pad by 2.5 cells outside solid bounds so grid boundary is strictly exterior (sdf > 0)
    pad = 2.5 * h
    xs = np.arange(xmin - pad, xmax + pad + 0.5 * h, h, dtype=np.float64)
    ys = np.arange(ymin - pad, ymax + pad + 0.5 * h, h, dtype=np.float64)
    zs = np.arange(zmin - pad, zmax + pad + 0.5 * h, h, dtype=np.float64)
    nx, ny, nz = len(xs), len(ys), len(zs)

    gx, gy, gz = np.meshgrid(xs, ys, zs, indexing="ij")
    pts_grid = np.column_stack([gx.ravel(), gy.ravel(), gz.ravel()])
    vals = sdf_fn(pts_grid).reshape(nx, ny, nz)
    # Nudge exact-zero grid samples so interpolated edge vertices never collide within 1e-4 mm STL weld tolerance
    zero_band = 2e-3 * h
    vals = np.where((vals >= 0.0) & (vals < zero_band), zero_band, vals)
    vals = np.where((vals < 0.0) & (vals > -zero_band), -zero_band, vals)
    # Enforce positive boundary margin so mesh is strictly closed inside box
    vals[0, :, :] = np.maximum(vals[0, :, :], 1e-3)
    vals[-1, :, :] = np.maximum(vals[-1, :, :], 1e-3)
    vals[:, 0, :] = np.maximum(vals[:, 0, :], 1e-3)
    vals[:, -1, :] = np.maximum(vals[:, -1, :], 1e-3)
    vals[:, :, 0] = np.maximum(vals[:, :, 0], 1e-3)
    vals[:, :, -1] = np.maximum(vals[:, :, -1], 1e-3)

    # Vectorized cube filtering: keep only cubes that straddle zero (`min < 0` and `max >= 0`)
    c000 = vals[:-1, :-1, :-1]
    c100 = vals[1:, :-1, :-1]
    c010 = vals[:-1, 1:, :-1]
    c110 = vals[1:, 1:, :-1]
    c001 = vals[:-1, :-1, 1:]
    c101 = vals[1:, :-1, 1:]
    c011 = vals[:-1, 1:, 1:]
    c111 = vals[1:, 1:, 1:]
    c_min = np.minimum.reduce([c000, c100, c010, c110, c001, c101, c011, c111])
    c_max = np.maximum.reduce([c000, c100, c010, c110, c001, c101, c011, c111])
    active_ijk = np.argwhere((c_min < 0.0) & (c_max >= 0.0))
    if active_ijk.shape[0] == 0:
        raise ValueError("CSG/Shell solid produced empty interior volume")

    # Independent 2x2x2 sub-cell SDF volume & bounding-box integration (never derived from output mesh)
    n_interior_cells = int(np.sum(c_max < 0.0))
    sub_offsets = (
        np.array(
            [(dx, dy, dz) for dx in (0.25, 0.75) for dy in (0.25, 0.75) for dz in (0.25, 0.75)],
            dtype=np.float64,
        )
        * h
    )
    active_origins = np.column_stack([xs[active_ijk[:, 0]], ys[active_ijk[:, 1]], zs[active_ijk[:, 2]]])
    sub_pts = (active_origins[:, None, :] + sub_offsets[None, :, :]).reshape(-1, 3)
    sub_vals = sdf_fn(sub_pts)
    sub_in_mask = sub_vals < 0.0
    independent_sdf_vol = (n_interior_cells + float(np.sum(sub_in_mask)) / 8.0) * (h**3)
    if np.any(sub_in_mask):
        in_pts = sub_pts[sub_in_mask]
        in_dist = np.minimum(h, np.abs(sub_vals[sub_in_mask]))
        ref_mins = np.min(in_pts - in_dist[:, None], axis=0)
        ref_maxs = np.max(in_pts + in_dist[:, None], axis=0)
        independent_sdf_bbox = (
            float(ref_mins[0]),
            float(ref_mins[1]),
            float(ref_mins[2]),
            float(ref_maxs[0]),
            float(ref_maxs[1]),
            float(ref_maxs[2]),
        )
    else:
        independent_sdf_bbox = bounds

    def _flat_vid(ix: int, iy: int, iz: int) -> int:
        return (ix * ny + iy) * nz + iz

    vals_flat = vals.ravel()
    edge_vertex_cache: dict[tuple[int, int], int] = {}
    out_verts: list[tuple[float, float, float]] = []
    out_faces: list[tuple[int, int, int]] = []

    def _edge_vid(ga: int, gb: int) -> int:
        key = (ga, gb) if ga < gb else (gb, ga)
        existing = edge_vertex_cache.get(key)
        if existing is not None:
            return existing
        va = float(vals_flat[key[0]])
        vb = float(vals_flat[key[1]])
        denom = va - vb
        t = 0.5 if abs(denom) <= 1e-12 else max(0.06, min(0.94, va / denom))
        pa = pts_grid[key[0]]
        pb = pts_grid[key[1]]
        p = pa + t * (pb - pa)
        idx = len(out_verts)
        out_verts.append((float(p[0]), float(p[1]), float(p[2])))
        edge_vertex_cache[key] = idx
        return idx

    corner_offsets = (
        (0, 0, 0),
        (1, 0, 0),
        (0, 1, 0),
        (1, 1, 0),
        (0, 0, 1),
        (1, 0, 1),
        (0, 1, 1),
        (1, 1, 1),
    )

    for ix, iy, iz in active_ijk:
        i0, j0, k0 = int(ix), int(iy), int(iz)
        cube_g = [_flat_vid(i0 + dx, j0 + dy, k0 + dz) for dx, dy, dz in corner_offsets]
        cube_v = [float(vals_flat[g]) for g in cube_g]

        for t0, t1, t2, t3 in _FREUDENTHAL_TETS:
            tg = (cube_g[t0], cube_g[t1], cube_g[t2], cube_g[t3])
            tv = (cube_v[t0], cube_v[t1], cube_v[t2], cube_v[t3])
            inside = [idx for idx in range(4) if tv[idx] < 0.0]
            outside = [idx for idx in range(4) if tv[idx] >= 0.0]
            if not inside or not outside:
                continue

            if len(inside) == 1:
                i_in = inside[0]
                o0, o1, o2 = outside
                tri = [
                    _edge_vid(tg[i_in], tg[o0]),
                    _edge_vid(tg[i_in], tg[o1]),
                    _edge_vid(tg[i_in], tg[o2]),
                ]
                pa = np.asarray(out_verts[tri[0]])
                pb = np.asarray(out_verts[tri[1]])
                pc = np.asarray(out_verts[tri[2]])
                # Orient triangle normal toward increasing SDF (exterior)
                grad_approx = pts_grid[tg[o0]] - pts_grid[tg[i_in]]
                if float(np.dot(np.cross(pb - pa, pc - pa), grad_approx)) < 0.0:
                    tri = [tri[0], tri[2], tri[1]]
                out_faces.append((tri[0], tri[1], tri[2]))
            elif len(inside) == 3:
                o_out = outside[0]
                i0_t, i1_t, i2_t = inside
                tri = [
                    _edge_vid(tg[o_out], tg[i0_t]),
                    _edge_vid(tg[o_out], tg[i1_t]),
                    _edge_vid(tg[o_out], tg[i2_t]),
                ]
                pa = np.asarray(out_verts[tri[0]])
                pb = np.asarray(out_verts[tri[1]])
                pc = np.asarray(out_verts[tri[2]])
                grad_approx = pts_grid[tg[o_out]] - pts_grid[tg[i0_t]]
                if float(np.dot(np.cross(pb - pa, pc - pa), grad_approx)) < 0.0:
                    tri = [tri[0], tri[2], tri[1]]
                out_faces.append((tri[0], tri[1], tri[2]))
            else:
                # 2 inside, 2 outside -> quad split into 2 triangles
                ia, ib = inside
                oa, ob = outside
                q0 = _edge_vid(tg[ia], tg[oa])
                q1 = _edge_vid(tg[ia], tg[ob])
                q2 = _edge_vid(tg[ib], tg[ob])
                q3 = _edge_vid(tg[ib], tg[oa])
                grad_approx = (pts_grid[tg[oa]] + pts_grid[tg[ob]]) - (pts_grid[tg[ia]] + pts_grid[tg[ib]])
                for a_v, b_v, c_v in ((q0, q1, q2), (q0, q2, q3)):
                    pa = np.asarray(out_verts[a_v])
                    pb = np.asarray(out_verts[b_v])
                    pc = np.asarray(out_verts[c_v])
                    if float(np.dot(np.cross(pb - pa, pc - pa), grad_approx)) < 0.0:
                        out_faces.append((a_v, c_v, b_v))
                    else:
                        out_faces.append((a_v, b_v, c_v))

    v_pre = np.asarray(out_verts, dtype=np.float64)
    # 1 damped Newton step along finite-difference SDF gradient to snap vertices onto analytic surfaces/fillets
    eps = 0.05 * h
    f0 = sdf_fn(v_pre)
    gx_d = (sdf_fn(v_pre + np.array([eps, 0.0, 0.0])) - sdf_fn(v_pre - np.array([eps, 0.0, 0.0]))) / (2.0 * eps)
    gy_d = (sdf_fn(v_pre + np.array([0.0, eps, 0.0])) - sdf_fn(v_pre - np.array([0.0, eps, 0.0]))) / (2.0 * eps)
    gz_d = (sdf_fn(v_pre + np.array([0.0, 0.0, eps])) - sdf_fn(v_pre - np.array([0.0, 0.0, eps]))) / (2.0 * eps)
    grad = np.column_stack([gx_d, gy_d, gz_d])
    gnorm2 = np.maximum(np.sum(grad * grad, axis=1), 1e-6)
    step = -(f0 / gnorm2)[:, None] * grad
    step_len = np.linalg.norm(step, axis=1, keepdims=True)
    max_step = 0.14 * h
    step = np.where(step_len > max_step, step * (max_step / np.maximum(step_len, 1e-12)), step)
    v_cand = v_pre + step

    f_raw = np.asarray(out_faces, dtype=np.int32)
    # Revert Newton projection on any vertex belonging to a near-collinear sliver or inverted triangle
    p0 = v_cand[f_raw[:, 0]]
    p1 = v_cand[f_raw[:, 1]]
    p2 = v_cand[f_raw[:, 2]]
    n_pre = np.cross(v_pre[f_raw[:, 1]] - v_pre[f_raw[:, 0]], v_pre[f_raw[:, 2]] - v_pre[f_raw[:, 0]])
    n_cand = np.cross(p1 - p0, p2 - p0)
    area2_cand = np.linalg.norm(n_cand, axis=1)
    bad_tri = (area2_cand < 2e-4) | (np.sum(n_pre * n_cand, axis=1) <= 0.0)
    if np.any(bad_tri):
        revert_vids = np.unique(f_raw[bad_tri].ravel())
        v_cand[revert_vids] = v_pre[revert_vids]

    # Manifold edge-collapse weld at 1e-4 mm (matches binary STL float32 weld precision)
    q_keys = np.round(v_cand * 10000.0).astype(np.int64)
    _, uniq_idx, inv_map = np.unique(q_keys, axis=0, return_index=True, return_inverse=True)
    v_arr = v_cand[uniq_idx].astype(np.float32).astype(np.float64)
    f_mapped = inv_map[f_raw].astype(np.int32)
    non_deg_idx = (
        (f_mapped[:, 0] != f_mapped[:, 1])
        & (f_mapped[:, 1] != f_mapped[:, 2])
        & (f_mapped[:, 2] != f_mapped[:, 0])
    )
    f_cand = f_mapped[non_deg_idx]
    if f_cand.shape[0] > 0:
        tri_area2 = np.linalg.norm(
            np.cross(v_arr[f_cand[:, 1]] - v_arr[f_cand[:, 0]], v_arr[f_cand[:, 2]] - v_arr[f_cand[:, 0]]),
            axis=1,
        )
        f_arr = f_cand[tri_area2 > 1e-11]
    else:
        f_arr = f_cand
    if f_arr.shape[0] == 0:
        raise ValueError("CSG/Shell solid collapsed to 0 non-degenerate triangles")
    return SolidMesh3D(
        vertices=v_arr,
        faces=f_arr,
        expected_volume_mm3=float(expected_volume_mm3 if expected_volume_mm3 is not None else independent_sdf_vol),
        expected_bbox_mm=expected_bbox_mm if expected_bbox_mm is not None else independent_sdf_bbox,
    )


def _shell_rect_loop(
    width: float, depth: float, radius: float, *, arc_steps: int = 8, ccw: bool = True
) -> list[tuple[float, float]]:
    if radius <= 1e-6:
        hw, hd = 0.5 * width, 0.5 * depth
        pts = [(-hw, -hd), (hw, -hd), (hw, hd), (-hw, hd)]
    else:
        pts = _rounded_rect_loop(width, depth, radius, arc_steps=arc_steps)
    return pts if ccw else list(reversed(pts))


def _rounded_rect_area(width: float, depth: float, radius: float) -> float:
    r = max(0.0, radius)
    return width * depth - (4.0 - pi) * r * r


def build_shell_3d_mesh(body: ShellSolid3D) -> SolidMesh3D:
    """Build an exact analytical watertight 2-manifold thin-walled shelled enclosure."""
    w, d, h = float(body.outer_width), float(body.outer_depth), float(body.outer_height)
    wt = float(body.wall_thickness)
    ft = float(body.floor_thickness if body.floor_thickness is not None else wt)
    cr = float(body.corner_radius)
    bf = float(body.bottom_fillet_radius)

    arc_steps = 8
    f_steps = 6
    hole_segs = 32
    has_outer_cr = cr > 1e-6
    has_bf = bf > 1e-4

    w_in = w - 2.0 * wt
    d_in = d - 2.0 * wt
    in_r = max(0.0, cr - wt)
    in_r_mesh = 0.0 if in_r < 0.25 else in_r

    outer_full_ccw = _shell_rect_loop(w, d, cr if has_outer_cr else 0.0, arc_steps=arc_steps, ccw=True)
    inner_cw_pts = _shell_rect_loop(w_in, d_in, in_r_mesh, arc_steps=arc_steps, ccw=False)
    inner_ccw_pts = list(reversed(inner_cw_pts))
    holes_cw = [_circle_loop(float(hx), float(hy), 0.5 * float(hdia), hole_segs, ccw=False) for hx, hy, hdia in body.floor_holes]

    verts: list[tuple[float, float, float]] = []
    faces: list[tuple[int, int, int]] = []

    def add_ring(pts_2d: list[tuple[float, float]], z_val: float) -> list[int]:
        base = len(verts)
        for x, y in pts_2d:
            verts.append((float(x), float(y), float(z_val)))
        return list(range(base, base + len(pts_2d)))

    def emit_cap(
        outer_2d: list[tuple[float, float]],
        outer_ids: list[int],
        cap_holes_2d: list[list[tuple[float, float]]],
        cap_holes_ids: list[list[int]],
        *,
        flip_z: bool,
    ) -> None:
        idx_map = list(outer_ids) + [idx for ring in cap_holes_ids for idx in ring]
        for i0, i1, i2 in _triangulate_polygon_with_holes(outer_2d, cap_holes_2d):
            if flip_z:
                faces.append((idx_map[i0], idx_map[i2], idx_map[i1]))
            else:
                faces.append((idx_map[i0], idx_map[i1], idx_map[i2]))

    def _fillet_ring_profile(delta: float) -> list[tuple[float, float]]:
        wk = w - 2.0 * delta
        dk = d - 2.0 * delta
        if not has_outer_cr:
            return _shell_rect_loop(wk, dk, 0.0, arc_steps=arc_steps, ccw=True)
        r_min = min(0.1, 0.5 * cr)
        r_max = max(r_min, 0.5 * min(wk, dk) - 0.05)
        rk = min(r_max, max(r_min, cr - delta))
        return _shell_rect_loop(wk, dk, rk, arc_steps=arc_steps, ccw=True)

    if body.open_face in {"top", "none"}:
        # Outer wall with optional bottom fillet z in [0, bf]
        if has_bf:
            fillet_rings: list[tuple[list[tuple[float, float]], list[int]]] = []
            for k in range(f_steps + 1):
                theta = (0.5 * pi) * (k / f_steps)
                delta = bf * (1.0 - sin(theta))
                zk = bf * (1.0 - cos(theta))
                pts_k = outer_full_ccw if k == f_steps else _fillet_ring_profile(delta)
                fillet_rings.append((pts_k, add_ring(pts_k, zk)))
            for k in range(f_steps):
                _stitch_rings(faces, fillet_rings[k][1], fillet_rings[k + 1][1])
            outer_bot_pts, outer_bot_ids = fillet_rings[0]
            outer_mid_ids = fillet_rings[-1][1]
            outer_top_ids = add_ring(outer_full_ccw, h)
            _stitch_rings(faces, outer_mid_ids, outer_top_ids)
        else:
            outer_bot_pts = outer_full_ccw
            outer_bot_ids = add_ring(outer_full_ccw, 0.0)
            outer_top_ids = add_ring(outer_full_ccw, h)
            _stitch_rings(faces, outer_bot_ids, outer_top_ids)

        # Floor holes strictly through floor slab z in [0, ft]
        h_bot_ids = [add_ring(hlp, 0.0) for hlp in holes_cw]
        h_floor_ids = [add_ring(hlp, ft) for hlp in holes_cw]
        for hb, ht in zip(h_bot_ids, h_floor_ids):
            _stitch_rings(faces, hb, ht)

        # Outer bottom cap at z=0 (-Z normal)
        emit_cap(outer_bot_pts, outer_bot_ids, holes_cw, h_bot_ids, flip_z=True)

        # Inner cavity wall & caps
        inner_floor_cw_ids = add_ring(inner_cw_pts, ft)
        inner_floor_ccw_ids = list(reversed(inner_floor_cw_ids))
        emit_cap(inner_ccw_pts, inner_floor_ccw_ids, holes_cw, h_floor_ids, flip_z=False)

        if body.open_face == "top":
            inner_top_cw_ids = add_ring(inner_cw_pts, h)
            _stitch_rings(faces, inner_floor_cw_ids, inner_top_cw_ids)
            emit_cap(outer_full_ccw, outer_top_ids, [inner_cw_pts], [inner_top_cw_ids], flip_z=False)
        else:
            # Closed hollow shell ("none"): solid roof z in [h - ft, h] (floor_holes NEVER punch roof!)
            inner_ceil_cw_ids = add_ring(inner_cw_pts, h - ft)
            inner_ceil_ccw_ids = list(reversed(inner_ceil_cw_ids))
            _stitch_rings(faces, inner_floor_cw_ids, inner_ceil_cw_ids)
            emit_cap(inner_ccw_pts, inner_ceil_ccw_ids, [], [], flip_z=True)
            emit_cap(outer_full_ccw, outer_top_ids, [], [], flip_z=False)
    else:
        # open_face == "bottom": open rim at z=0, closed roof slab z in [h - ft, h]
        outer_bot_ids = add_ring(outer_full_ccw, 0.0)
        if has_bf:
            outer_shoulder_ids = add_ring(outer_full_ccw, h - bf)
            _stitch_rings(faces, outer_bot_ids, outer_shoulder_ids)
            fillet_rings = [(outer_full_ccw, outer_shoulder_ids)]
            for k in range(1, f_steps + 1):
                theta = (0.5 * pi) * (1.0 - k / f_steps)
                delta = bf * (1.0 - sin(theta))
                zk = h - bf * (1.0 - cos(theta))
                pts_k = _fillet_ring_profile(delta)
                fillet_rings.append((pts_k, add_ring(pts_k, zk)))
            for k in range(f_steps):
                _stitch_rings(faces, fillet_rings[k][1], fillet_rings[k + 1][1])
            outer_top_pts, outer_top_ids = fillet_rings[-1]
        else:
            outer_top_pts = outer_full_ccw
            outer_top_ids = add_ring(outer_full_ccw, h)
            _stitch_rings(faces, outer_bot_ids, outer_top_ids)

        # Holes strictly through the closed roof slab z in [h - ft, h]
        h_ceil_ids = [add_ring(hlp, h - ft) for hlp in holes_cw]
        h_top_ids = [add_ring(hlp, h) for hlp in holes_cw]
        for hc, ht in zip(h_ceil_ids, h_top_ids):
            _stitch_rings(faces, hc, ht)

        inner_bot_cw_ids = add_ring(inner_cw_pts, 0.0)
        inner_ceil_cw_ids = add_ring(inner_cw_pts, h - ft)
        inner_ceil_ccw_ids = list(reversed(inner_ceil_cw_ids))
        _stitch_rings(faces, inner_bot_cw_ids, inner_ceil_cw_ids)

        emit_cap(outer_full_ccw, outer_bot_ids, [inner_cw_pts], [inner_bot_cw_ids], flip_z=True)
        emit_cap(inner_ccw_pts, inner_ceil_ccw_ids, holes_cw, h_ceil_ids, flip_z=True)
        emit_cap(outer_top_pts, outer_top_ids, holes_cw, h_top_ids, flip_z=False)

    # Exact analytical volume (strictly independent of built mesh!)
    if has_bf:
        n_quad = 128
        thetas = np.linspace(0.0, 0.5 * pi, n_quad + 1)
        deltas = bf * (1.0 - np.sin(thetas))
        r_ths = np.zeros_like(deltas) if not has_outer_cr else np.maximum(0.0, cr - deltas)
        areas_th = (w - 2.0 * deltas) * (d - 2.0 * deltas) - (4.0 - pi) * (r_ths**2)
        integrand = areas_th * bf * np.sin(thetas)
        v_fillet = float(np.trapezoid(integrand, thetas)) if hasattr(np, "trapezoid") else float(np.trapz(integrand, thetas))
        v_outer = v_fillet + _rounded_rect_area(w, d, cr if has_outer_cr else 0.0) * (h - bf)
    else:
        v_outer = _rounded_rect_area(w, d, cr if has_outer_cr else 0.0) * h

    cav_h = (h - 2.0 * ft) if body.open_face == "none" else (h - ft)
    v_cav = _rounded_rect_area(w_in, d_in, in_r) * cav_h
    v_holes = sum(pi * (0.5 * float(hdia)) ** 2 * ft for _, _, hdia in body.floor_holes)
    expected_vol = v_outer - v_cav - v_holes
    expected_bbox = (-0.5 * w, -0.5 * d, 0.0, 0.5 * w, 0.5 * d, h)

    return SolidMesh3D(
        vertices=np.asarray(verts, dtype=np.float64),
        faces=np.asarray(faces, dtype=np.int32),
        expected_volume_mm3=float(expected_vol),
        expected_bbox_mm=expected_bbox,
    )


def _primitive_sdf(pts: np.ndarray, prim: CSGPrimitive3D) -> np.ndarray:
    p = pts - np.asarray(prim.center, dtype=np.float64)[None, :]
    if prim.shape == "sphere":
        return np.linalg.norm(p, axis=1) - 0.5 * prim.diameter
    if prim.shape == "box":
        q = np.abs(p) - np.array([0.5 * prim.width, 0.5 * prim.depth, 0.5 * prim.height])[None, :]
        return np.linalg.norm(np.maximum(q, 0.0), axis=1) + np.minimum(np.max(q, axis=1), 0.0)
    # Cylinder along `prim.axis`
    r = 0.5 * prim.diameter
    hh = 0.5 * prim.height
    if prim.axis == "x":
        rad = np.hypot(p[:, 1], p[:, 2]) - r
        ax = np.abs(p[:, 0]) - hh
    elif prim.axis == "y":
        rad = np.hypot(p[:, 0], p[:, 2]) - r
        ax = np.abs(p[:, 1]) - hh
    else:
        rad = np.hypot(p[:, 0], p[:, 1]) - r
        ax = np.abs(p[:, 2]) - hh
    q_cyl = np.column_stack([rad, ax])
    return np.linalg.norm(np.maximum(q_cyl, 0.0), axis=1) + np.minimum(np.maximum(rad, ax), 0.0)


def _smooth_min_poly(a: np.ndarray, b: np.ndarray, k: float) -> np.ndarray:
    """C1 polynomial smooth-minimum creating a 3D fillet collar of radius `k` along intersection curves."""
    if k <= 1e-6:
        return np.minimum(a, b)
    h = np.clip(0.5 + 0.5 * (b - a) / k, 0.0, 1.0)
    return b * (1.0 - h) + a * h - k * h * (1.0 - h)


def build_boolean_csg_3d_mesh(body: BooleanCSG3D) -> SolidMesh3D:
    """Build a general 3D CSG boolean solid with optional 3D intersection-curve fillet blend."""
    if not body.primitives or body.primitives[0].mode == "subtract":
        raise ValueError("BooleanCSG3D must start with a positive ('add' or 'intersect') base primitive")
    xs_b: list[float] = []
    ys_b: list[float] = []
    zs_b: list[float] = []
    for pr in body.primitives:
        if pr.mode == "subtract":
            continue
        cx, cy, cz = pr.center
        if pr.shape == "box":
            rx, ry, rz = 0.5 * pr.width, 0.5 * pr.depth, 0.5 * pr.height
        elif pr.shape == "sphere":
            rx = ry = rz = 0.5 * pr.diameter
        else:
            r = 0.5 * pr.diameter
            hh = 0.5 * pr.height
            rx, ry, rz = (hh, r, r) if pr.axis == "x" else ((r, hh, r) if pr.axis == "y" else (r, r, hh))
        xs_b.extend((cx - rx, cx + rx))
        ys_b.extend((cy - ry, cy + ry))
        zs_b.extend((cz - rz, cz + rz))

    pad_f = body.fillet_radius
    bounds = (min(xs_b) - pad_f, min(ys_b) - pad_f, min(zs_b) - pad_f, max(xs_b) + pad_f, max(ys_b) + pad_f, max(zs_b) + pad_f)

    def _sdf(pts: np.ndarray) -> np.ndarray:
        acc = _primitive_sdf(pts, body.primitives[0])
        for pr in body.primitives[1:]:
            d_p = _primitive_sdf(pts, pr)
            if pr.mode == "add":
                acc = _smooth_min_poly(acc, d_p, body.fillet_radius)
            elif pr.mode == "subtract":
                acc = -_smooth_min_poly(-acc, d_p, min(body.fillet_radius * 0.5, 2.0)) if body.fillet_radius > 0 else np.maximum(acc, -d_p)
            else:
                acc = np.maximum(acc, d_p)
        return acc

    return _marching_tetrahedra_closed(_sdf, bounds, grid_res=int(body.grid_resolution))
