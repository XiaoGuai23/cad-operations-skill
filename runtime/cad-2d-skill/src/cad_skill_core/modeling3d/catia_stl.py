"""Offline checks for named binary STL streams exported alongside CATIA files.

STL has no unit metadata. Callers must independently establish millimetres.
Segment names are labels, never paths, part identifiers or proof of a match.
"""

from __future__ import annotations

import os
from pathlib import Path
import stat
import struct

import numpy as np


_HEADER = struct.Struct("<80sI")
_FACET = np.dtype([("normal", "<f4", (3,)), ("vertices", "<f4", (3, 3)), ("attribute", "<u2")])
_MAX_SEGMENTS = 1024
_MAX_SEGMENT_TRIANGLES = 500_000
_MAX_TOTAL_TRIANGLES = 2_000_000


def _check_faces(points: np.ndarray) -> np.ndarray:
    if not np.isfinite(points).all():
        raise ValueError("STL contains non-finite coordinates")
    u = points[:, 1] - points[:, 0]
    v = points[:, 2] - points[:, 0]
    normals = np.cross(u, v)
    longest_sq = np.maximum(np.sum(u * u, axis=1), np.sum(v * v, axis=1))
    if np.any(np.linalg.norm(normals, axis=1) <= 1e-12 * longest_sq):
        raise ValueError("STL contains a degenerate triangle")
    return normals


def read_catia_stl_segments(path: Path | str) -> list[tuple[str, np.ndarray]]:
    """Read consecutive named STL records, preserving order and repeated names.

    Each returned float64 array has shape (triangle_count, 3, 3). No geometry
    is repaired, merged, scaled or inferred. Closure is checked when fitting.
    """
    parts = []
    total = 0
    with Path(path).open("rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
            raise ValueError("Expected a nonempty regular binary STL file")
        if info.st_size > _MAX_TOTAL_TRIANGLES * _FACET.itemsize + _MAX_SEGMENTS * _HEADER.size:
            raise ValueError("STL exceeds the offline verification size limit")
        while stream.tell() < info.st_size:
            if len(parts) >= _MAX_SEGMENTS:
                raise ValueError("Too many STL segments")
            header = stream.read(_HEADER.size)
            if len(header) != _HEADER.size:
                raise ValueError("Truncated STL segment header or trailing bytes")
            raw_name, count = _HEADER.unpack(header)
            name = raw_name.strip(b" \x00").decode("utf-8")
            if not name or not name.isprintable():
                raise ValueError("Expected a printable STL segment name")
            total += count
            if not 0 < count <= _MAX_SEGMENT_TRIANGLES or total > _MAX_TOTAL_TRIANGLES:
                raise ValueError("Invalid or excessive STL triangle count")
            size = count * _FACET.itemsize
            if size > info.st_size - stream.tell():
                raise ValueError("Truncated STL triangle data")
            data = stream.read(size)
            if len(data) != size:
                raise ValueError("Truncated STL triangle data")
            facets = np.frombuffer(data, dtype=_FACET)
            if np.any(facets["attribute"]):
                raise ValueError("Unsupported STL attribute data")
            if not np.isfinite(facets["normal"]).all():
                raise ValueError("STL contains non-finite normals")
            points = facets["vertices"].astype(np.float64)
            normals = _check_faces(points)
            # Zero normals are permitted by common exporters. A supplied normal
            # must not contradict the winding of the three recorded vertices.
            if np.any(np.sum(normals * facets["normal"], axis=1) < 0):
                raise ValueError("STL normal disagrees with face winding")
            parts.append((name, points))
        if stream.read(1) or os.fstat(stream.fileno()).st_mtime_ns != info.st_mtime_ns:
            raise ValueError("STL changed during verification")
    return parts


class UnpairedSTLEdges(ValueError):
    """Open directed edges. Never assume these are coincident by proximity."""


def _indexed_triangles(triangles: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Index exact vertex coincidences by first appearance, without welding seams."""
    array = np.asarray(triangles)
    if array.ndim != 3 or array.shape[1:] != (3, 3) or not 4 <= len(array) <= _MAX_SEGMENT_TRIANGLES:
        raise ValueError("Expected a bounded three-dimensional STL shell")
    if array.dtype.kind not in "iuf" or np.max(np.abs(array)) > np.finfo(np.float32).max:
        raise ValueError("Expected binary STL vertex coordinates")
    points = array.astype(np.float64, copy=False)
    _check_faces(points)
    vertices, first, inverse = np.unique(
        points.reshape(-1, 3), axis=0, return_index=True, return_inverse=True,
    )
    order = np.argsort(first)
    ids = np.argsort(order)[inverse].reshape(-1, 3)
    if len(np.unique(np.sort(ids, axis=1), axis=0)) != len(ids):
        raise ValueError("STL shell contains duplicate faces")
    return vertices[order], ids


def _opposites(ids: np.ndarray, size: int) -> np.ndarray:
    # Every directed half-edge must have exactly one oppositely wound partner.
    a = ids.ravel()
    b = np.roll(ids, -1, axis=1).ravel()
    directed, reverse = a * size + b, b * size + a
    order, other = np.argsort(directed), np.argsort(reverse)
    if np.any(directed[order[1:]] == directed[order[:-1]]):
        raise ValueError("STL shell has inconsistent winding or a non-manifold edge")
    if not np.array_equal(directed[order], reverse[other]):
        raise UnpairedSTLEdges("STL shell has an open seam, inconsistent winding or non-manifold edge")
    opposite = np.empty_like(order)
    opposite[order] = other
    return opposite


def _ordered_shell(triangles: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    vertices, ids = _indexed_triangles(triangles)
    _opposites(ids, len(vertices))
    return vertices, ids


def _shell_groups(ids: np.ndarray, opposite: np.ndarray) -> np.ndarray:
    """Require one cyclic fan at each vertex, then group by shared edges."""
    half = np.arange(ids.size)
    # After crossing a paired edge, the next corner starts at the original
    # vertex. Propagate the minimum corner around each cycle by doubling.
    degree = np.bincount(ids.ravel())
    successor = opposite - opposite % 3 + (opposite + 1) % 3
    first = half
    for _ in range(int(degree.max()).bit_length()):
        first = np.minimum(first, first[successor])
        successor = successor[successor]
    if np.count_nonzero(half == first) != np.count_nonzero(degree):
        raise ValueError("STL vertex has more than one incident fan")

    # Merge the larger root into a smaller one, compress all paths and
    # discard already joined pairs. No labels depend on STL triangle order.
    selected = half < opposite
    a, b = half[selected] // 3, opposite[selected] // 3
    roots = np.arange(len(ids))
    while len(a):
        np.minimum.at(roots, np.maximum(a, b), np.minimum(a, b))
        while not np.array_equal(roots, roots[roots]):
            roots = roots[roots]
        a, b = roots[a], roots[b]
        keep = a != b
        a, b = a[keep], b[keep]
    return np.unique(roots, return_inverse=True)[1].reshape(-1)


def _native_shells(step: Path):
    from OCP.BRep import BRep_Tool
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps
    from OCP.TopAbs import TopAbs_SHELL
    from OCP.TopExp import TopExp_Explorer

    from .step_brep import read_step

    shape = read_step(step)
    shells = TopExp_Explorer(shape, TopAbs_SHELL)
    while shells.More():
        shell = shells.Current()
        if not BRep_Tool.IsClosed_s(shell):
            raise ValueError("STEP shell has a free boundary")
        props = GProp_GProps()
        BRepGProp.VolumeProperties_s(shell, props, True)
        yield shell, props.Mass()
        shells.Next()


def _native_shell_volumes(step: Path) -> np.ndarray:
    return np.fromiter((mass for _, mass in _native_shells(step)), dtype=float)


def _check_mixed_winding(step: Path, raw: np.ndarray, group: np.ndarray, volume: np.ndarray) -> float:
    """Bind signs spatially so a cavity and a separate solid cannot exchange winding."""
    from OCP.Bnd import Bnd_Box
    from OCP.BRepBndLib import BRepBndLib

    # Compute boxes independently of orientation. Matching by sign first
    # could select a different shell and conceal reversed triangle winding.
    if len(volume) > 4096:
        raise ValueError("Too many mixed-winding shells for pairwise comparison")
    lo = np.full((len(volume), 3), np.inf)
    hi = np.full_like(lo, -np.inf)
    np.minimum.at(lo, group, raw.min(axis=1))
    np.maximum.at(hi, group, raw.max(axis=1))
    bounds = np.column_stack((lo, hi))
    used = set()
    worst = 0.
    for shell, mass in _native_shells(step):
        box = Bnd_Box()
        BRepBndLib.AddOptimal_s(shell, box, False, False)
        if box.IsVoid() or box.IsOpen() or not np.isfinite(mass) or mass == 0:
            raise ValueError("Invalid STEP shell bounds or mass")
        delta = np.max(np.abs(bounds - box.Get()), axis=1)
        # Same maximum bounding-box discrepancy as the component STL screen.
        matches = np.flatnonzero(delta <= .1)
        if len(matches) != 1 or matches[0] in used:
            raise ValueError("STL shell location is missing or ambiguous")
        index = int(matches[0])
        if np.sign(mass) != np.sign(volume[index]):
            raise ValueError("STL winding differs at the corresponding STEP shell")
        used.add(index)
        worst = max(worst, float(delta[index]))
    if len(used) != len(volume):
        raise ValueError("Incomplete STEP shell location evidence")
    return worst


def check_mesh_shells(step: Path, triangles: np.ndarray) -> dict:
    """Compare shell count and orientation against an independently verified STEP."""
    vertices, ids = _indexed_triangles(triangles)
    evidence = {}
    try:
        opposite = _opposites(ids, len(vertices))
    except UnpairedSTLEdges:
        from .catia_trim_mesh import split_trim_topology

        # Only a separately witnessed native trim can join two vertex IDs.
        # The original triangle coordinates are still used for the volume.
        ids, evidence["native_trim_check"] = split_trim_topology(step, vertices, ids)
        opposite = _opposites(ids, len(vertices))
    group = _shell_groups(ids, opposite)
    native = _native_shell_volumes(step)
    counts = np.bincount(group)
    if not len(native) or len(native) != len(counts):
        raise ValueError(f"STL shell count {len(counts)} disagrees with STEP shell count {len(native)}")

    raw = np.asarray(triangles, dtype=float)
    centers = np.column_stack([np.bincount(group, weights=value) for value in raw.mean(axis=1).T])
    centers /= counts[:, None]
    a, b, c = (raw - centers[group, None]).transpose(1, 0, 2)
    volume = np.bincount(group, weights=np.einsum("ij,ij->i", a, np.cross(b, c)) / 6)
    if (not np.isfinite([volume, native]).all() or np.any(native == 0)
            or not np.array_equal(np.sort(np.sign(volume)), np.sort(np.sign(native)))):
        raise ValueError("STL shell winding does not match the native STEP shells")
    if np.any(native < 0) and np.any(native > 0):
        evidence["max_shell_bbox_delta_mm"] = _check_mixed_winding(step, raw, group, volume)
    return {
        "method": "native_shell_count_and_winding", "native_shell_count": len(native),
        "mesh_shell_count": len(counts), "inward_shell_count": int(np.count_nonzero(native < 0)),
        "coordinates_modified": False, "geometry_equivalence_verified": False, **evidence,
    }


def fit_catia_stl_placement(
    local_triangles: np.ndarray,
    assembly_triangles: np.ndarray,
    *,
    tolerance_mm: float = 1e-4,
) -> dict:
    """Fit a proper rigid pose only for corresponding ordered mesh topology.

    The 4x4 transform maps local homogeneous column vectors to assembly space.
    Errors are measured over distinct vertices. Retessellation, reordering and
    ambiguous correspondences are not resolved by nearest-neighbour matching.
    """
    if not np.isfinite(tolerance_mm) or tolerance_mm <= 0:
        raise ValueError("STL fitting tolerance must be finite and positive")
    source, source_ids = _ordered_shell(local_triangles)
    target, target_ids = _ordered_shell(assembly_triangles)
    return _fit_indexed(source, source_ids, target, target_ids, tolerance_mm)


def _fit_indexed(source, source_ids, target, target_ids, tolerance_mm):
    if not np.array_equal(source_ids, target_ids):
        raise ValueError("STL ordered triangle topology does not match")
    x0, y0 = source.mean(axis=0), target.mean(axis=0)
    x, y = source - x0, target - y0
    u, singular, vt = np.linalg.svd(x.T @ y)
    if singular[-1] <= 1e-14 * singular[0]:
        raise ValueError("STL correspondence is rank deficient")
    rotation = vt.T @ u.T
    if np.linalg.det(rotation) < 0:
        raise ValueError("STL correspondence would require a reflection")
    translation = y0 - rotation @ x0
    residuals = np.linalg.norm(source @ rotation.T + translation - target, axis=1)
    maximum = float(residuals.max())
    if not np.isfinite(maximum) or maximum > tolerance_mm:
        raise ValueError(f"STL rigid fit error {maximum:g} mm exceeds {tolerance_mm:g} mm")
    world = np.eye(4)
    world[:3, :3], world[:3, 3] = rotation, translation
    return {
        "world_transform_4x4": world.tolist(),
        "rms_error_mm": float(np.sqrt(np.mean(residuals**2))),
        "max_error_mm": maximum,
        "triangle_count": len(source_ids),
        "vertex_count": len(source),
    }
