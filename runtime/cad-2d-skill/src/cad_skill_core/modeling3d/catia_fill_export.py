"""Attach proved planar CATIA profiles to a checked solid for explicit review.

The pinned exporter writes one STEP record per line. The existing definition,
solid, and auxiliary curves are retained byte for byte. Only the supplemental
shape representation gains references to new single-face open shells.
"""

from __future__ import annotations

from hashlib import sha256
import math
from pathlib import Path
import re
import struct

import numpy as np

from cad_skill_core.revision.common import sha256_file

from .catia_auxiliary import _require
from .catia_input import _READER_SHA256, _region_topology
from .catia_mixed import _EPS, _readback
from .catia_recovery import _MAX_CADIR, _READER, _read
from .step_brep import read_step

_MAX_REVIEW_STEP = 16 * 1024 * 1024


def _real(x) -> str:
    value = float(x)
    _require(math.isfinite(value))
    mantissa, exponent, power = format(value, ".17G").partition("E")
    return mantissa + ("" if "." in mantissa else ".") + exponent + power


def _coords(vec):
    return "(" + ",".join(map(_real, vec)) + ")"


def _vector(x):
    a = np.asarray(x, dtype=float)
    _require(a.shape == (3,) and np.isfinite(a).all())
    return a


def _profile(p):
    z, u = _vector(p["normal"]), _vector(p["u_axis"])
    _require(abs(z @ z - 1.) < 1e-10 and abs(u @ u - 1.) < 1e-10 and abs(z @ u) < 1e-10)
    _require(bool(p["native_id"]) and bool(p["evidence"]))
    if "points" in p:
        _require("outer_radius" not in p and len(p["points"]) in (3, 4))
        points = [_vector(v) for v in p["points"]]
        origin = points[0]
        edges = [b - a for a, b in zip(points, points[1:] + points[:1])]
        _require(all(abs((v - origin) @ z) <= _EPS for v in points))
        _require(all(np.linalg.norm(d) > _EPS for d in edges))
        _require(all(np.cross(a, b) @ z > _EPS for a, b in zip(edges, edges[1:] + edges[:1])))
        area = sum(np.cross(a - origin, b - origin) @ z for a, b in zip(points, points[1:])) / 2.
    else:
        origin = _vector(p["center"])
        r, hole = float(p["outer_radius"]), float(p["inner_radius"])
        _require(0 <= hole < r - _EPS and (hole == 0 or hole > _EPS))
        area = math.pi * (r - hole) * (r + hole)
    _require(math.isfinite(area) and area > _EPS)
    return origin, z, u, float(area)


def _write_sheet(emit, profile):
    origin, z, u, _ = _profile(profile)

    def point(v):
        return emit("CARTESIAN_POINT", _coords(v))

    def vertex(v):
        return emit("VERTEX_POINT", point(v))

    def edge(a, b, curve):
        ref = emit("EDGE_CURVE", f"{a},{b},{curve},.T.")
        return emit("ORIENTED_EDGE", f"*,*,{ref},.T.")

    def loop(refs):
        return emit("EDGE_LOOP", "(" + ",".join(refs) + ")")

    axis = emit("DIRECTION", _coords(z))
    direction = emit("DIRECTION", _coords(u))
    frame = emit("AXIS2_PLACEMENT_3D", f"{point(origin)},{axis},{direction}")
    plane = emit("PLANE", frame)

    def circle(radius):
        # Each half references the same circle with increasing parameter.
        ref = emit("CIRCLE", f"{frame},{_real(radius)}")
        a, b = vertex(origin + radius * u), vertex(origin - radius * u)
        return loop([edge(a, b, ref), edge(b, a, ref)])

    if "points" in profile:
        pts = [_vector(v) for v in profile["points"]]
        vertices = [vertex(v) for v in pts]
        edges = []
        for i, a in enumerate(pts):
            j = (i + 1) % len(pts)
            line = pts[j] - a
            d = emit("DIRECTION", _coords(line / np.linalg.norm(line)))
            vector = emit("VECTOR", f"{d},1.")
            support = emit("LINE", f"{point(a)},{vector}")
            edges.append(edge(vertices[i], vertices[j], support))
        outer = loop(edges)
    else:
        outer = circle(profile["outer_radius"])
    bounds = [emit("FACE_OUTER_BOUND", f"{outer},.T.")]
    if profile.get("inner_radius"):
        inner = circle(profile["inner_radius"])
        bounds.append(emit("FACE_BOUND", f"{inner},.F."))
    face = emit("ADVANCED_FACE", f"({','.join(bounds)}),{plane},.T.")
    shell = emit("OPEN_SHELL", f"({face})")
    return emit("SHELL_BASED_SURFACE_MODEL", f"({shell})")


def _supplement(data: bytes, profiles: list[dict]) -> bytes:
    _require(0 < len(profiles) <= 2 and len(data) <= _MAX_REVIEW_STEP)
    _require(len({p["native_id"] for p in profiles}) == len(profiles))
    header, body = data.decode("ascii").split("\nDATA;\n")
    body, tail = body.split("\nENDSEC;\n")
    _require(tail.strip() == "END-ISO-10303-21;")
    _require("OPEN_SHELL(" not in body and "SHELL_BASED_SURFACE_MODEL(" not in body)
    ids = re.findall(r"^#([1-9]\d*) = ", body, re.M)
    _require(len(ids) == len(set(ids)) == body.count("\n") + 1)
    last = max(map(int, ids))
    (rep, group, context), = re.findall(r"^(#\d+) = SHAPE_REPRESENTATION\('',\((#\d+)\),(#\d+)\);$", body, re.M)
    _require(re.search(rf"^{group} = GEOMETRIC_(?:CURVE_)?SET\(", body, re.M))
    brep, = re.findall(rf"^(#\d+) = ADVANCED_BREP_SHAPE_REPRESENTATION\('',\([#\d,]+\),{context}\);$", body, re.M)
    _require(body.count(f"SHAPE_REPRESENTATION_RELATIONSHIP('','',{brep},{rep});") == 1)
    _require(len(re.findall(rf" = SHAPE_DEFINITION_REPRESENTATION\(#\d+,{brep}\);", body)) == 1)
    extra = []

    def emit(kind, args):
        key = f"#{last + len(extra) + 1}"
        extra.append(f"{key} = {kind}('',{args});")
        return key

    objects = [_write_sheet(emit, p) for p in profiles] + [group]
    old = f"{rep} = SHAPE_REPRESENTATION('',({group}),{context});"
    new = f"{rep} = SHAPE_REPRESENTATION('',({','.join(objects)}),{context});"
    _require(body.count(old) == 1)
    result = "\n".join([header, "DATA;", body.replace(old, new), *extra, "ENDSEC;", tail]).encode("ascii")
    _require(len(result) <= _MAX_REVIEW_STEP)
    return result


def _extract(model, part):
    from .catia_fill_sketch import extract_planar_triangles, has_sketch_boundary

    if has_sketch_boundary(model):
        profiles = extract_planar_triangles(model)
        _require(len(profiles) == 2 and all(len(p["points"]) == 3 for p in profiles))
        return "native_sketch_triangles", profiles

    from .catia_fill_cgm import extract_planar_discs
    from .catia_fill_rectangle import extract_planar_rectangles

    # Require one unique full proof. Never take the closest-looking profile.
    matches = []
    for method, extractor in (("native_cgm_round_fill", extract_planar_discs),
                              ("native_cgm_rectangular_fill", extract_planar_rectangles)):
        try:
            profiles = extractor(model, part)
        except ValueError:
            continue
        _require(len(profiles) == 1)
        matches.append((method, profiles))
    result, = matches
    return result


def _original_bodies(step):
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_SHAPE, TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    from .catia_mixed import _auxiliary_curves

    shape = read_step(step)

    def walk(kind, avoid=TopAbs_SHAPE):
        it = TopExp_Explorer(shape, kind, avoid)
        while it.More():
            yield it.Current()
            it.Next()

    solid, = walk(TopAbs_SOLID)
    _require(next(walk(TopAbs_FACE, TopAbs_SOLID), None) is None)
    return _region_topology(solid), _auxiliary_curves(walk(TopAbs_EDGE, TopAbs_FACE))


def _append_profiles(step, digest, profiles, geometry):
    _require(geometry["solid_count"] == 1 and geometry["self_intersection_check"] == "passed")
    _require(0 < step.stat().st_size <= _MAX_REVIEW_STEP)
    with step.open("rb") as src:
        raw = src.read(_MAX_REVIEW_STEP + 1)
    _require(sha256(raw).hexdigest() == digest)
    data = _supplement(raw, profiles)
    topology, curves = _original_bodies(step)
    _require(topology[0] == geometry["face_count"])
    _require(sha256_file(step) == digest)
    sheets = {}
    for p in profiles:
        key = tuple(sorted(map(tuple, p["points"]))) if "points" in p else None
        sheets[key] = p["native_id"], p["normal"], _profile(p)[3]
    _require(len(sheets) == len(profiles) and (None not in sheets or len(sheets) == 1))
    target = step.with_name("restored-fills.step")
    with target.open("xb") as stream:
        stream.write(data)
    checked = _readback(target, sheets, geometry, sum(curves.values()), topology,
                        restored={p["native_id"]: p for p in profiles}, original_curves=curves)
    _require(sha256_file(target) == sha256(data).hexdigest())
    return target, checked


def restore_planar_fills(part: Path, step: Path, digest: str, report: dict, geometry: dict):
    """Only run after the ordinary solid-only transfer and its checks succeeded."""
    try:
        _require(report["reader"] == _READER and report["reader_sha256"] == _READER_SHA256)
        inventory = report["native_fill_inventory"]
        _require(inventory["status"] == "unresolved" and inventory["sheet_body_count"] == 0)
        _require(inventory["declared_feature_count"] == len(inventory["unresolved_feature_offsets"]) == 1)
        _require(inventory["declared_boundary_count"] == 2)
        path = part.with_name("model.cadir.json")
        model = _read(path, _MAX_CADIR)
        _require(sha256_file(path) == report["native_cadir_sha256"])
        method, profiles = _extract(model, part)
        target, result = _append_profiles(step, digest, profiles, geometry)
        info = {
            "method": method, "solid_step_sha256": digest, "solid_readback": "passed",
            "source_fill_offsets": inventory["unresolved_feature_offsets"],
            "restored_sheet_count": len(profiles), "profiles": profiles,
            "visibility_verified": False, "feature_history_verified": False,
        }
        updated = {
            **report, "repairs": [*report.get("repairs", ()), info],
            "reported_face_count": result["face_count"], "reported_body_count": 1 + len(profiles),
            "native_fill_inventory": {
                **inventory, "status": "reconstructed_for_review", "unresolved_feature_offsets": [],
                "reconstructed_sheet_count": len(profiles), "visibility_verified": False,
            },
        }
        return target, updated, result
    except (KeyError, TypeError, AttributeError, IndexError, OverflowError, ValueError,
            RecursionError, RuntimeError, struct.error) as exc:
        raise ValueError("CATPart 含未核实的 Fill 声明，无法确认独立平面片完整，已停止混合审图导出。") from exc
