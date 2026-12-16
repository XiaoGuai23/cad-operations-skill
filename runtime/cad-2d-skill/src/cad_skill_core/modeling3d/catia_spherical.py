"""Recover an omitted internal great-circle seam on two matching spherical patches.

The two outer semicircles fix the boundary of the hemisphere. The common
sphere and antipodal endpoints alone cannot determine a seam. Require both
the two face boxes and a unique stored local frame at the split meridian.
"""

from __future__ import annotations

from collections import Counter
import math
import re
import struct

import numpy as np


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError("Ambiguous spherical seam")


def _xyz(value: dict) -> np.ndarray:
    coord = np.array([value[k] for k in "xyz"], dtype=float)
    _require(np.isfinite(coord).all())
    return coord


def _marker(item: dict, kind: str, suffix: bytes) -> bytes:
    source = item["source_object"]
    _require(source["format"] == "catia" and not source["instance_path"])
    tag = source["object_id"].removeprefix(kind)
    _require(source["object_id"] == kind + tag and bool(re.fullmatch(r"[0-9a-f]{6,8}", tag)))
    return struct.pack("<I", int(tag, 16)) + b"\x12\x00\x33" + suffix


def _boxes(native: dict, curve: dict, surfaces: list, sphere: dict) -> list:
    # The support record and both sphere records must occur exactly once
    # together in the same native storage segment, with identical binary32
    # centre and radius. Face records also carry centre/half-size boxes.
    support = _marker(curve, "cgm-edge-support:", b"\x37")
    tags = [_marker(s, "cgm-carrier:", b"\x35") for s in surfaces]
    _require(tags[0] != tags[1])
    payloads = (bytes.fromhex(s["data"]) for s in native["finjpl_segments"]
                if s["family"] == "storage" and s["type_word"] == 142)
    raw, = (data for data in payloads if support in data)
    _require(raw.startswith(b"FINJPL  \x00\x00\x00\x8e"))
    expected = (*_xyz(sphere["center"]), sphere["radius"])
    boxes = []
    for key in (support, *tags):
        _require(raw.count(key) == 1)
        offset = raw.index(key)
        _require(struct.unpack_from(">4f", raw, offset + 8) == expected)
        if key != support:
            box = np.array(struct.unpack_from("<6f", raw, offset + 24))
            _require(np.isfinite(box).all() and (box[3:] > 0).all())
            boxes.append((box[:3], box[3:]))
    return boxes


def _vectors(data: bytes, prefix: bytes, count: int) -> np.ndarray | None:
    """Read only the explicit-double and zero encodings of a known vector block."""
    if data.count(prefix) != 1:
        return None
    pos = data.index(prefix) + len(prefix)
    values = []
    for _ in range(3 * count):
        if data[pos] == 0xE8:
            values.append(0.0)
            pos += 1
        elif data[pos] == 0xE6:
            values.append(struct.unpack_from("<d", data, pos + 1)[0])
            pos += 9
        else:
            return None
    if not data.startswith(b"\x81\x81\x81\x81\x06", pos):
        return None
    _require(all(map(math.isfinite, values)))
    return np.array(values).reshape(count, 3)


def _frames(native: dict, center: np.ndarray):
    """Resolve one-based field tokens against their own object graph's catalog."""
    names = ("MRGEPoint", "RGEBlocMath", "LocalAxis", "TTRSLocalAxis")
    entries = {}
    for item in native["catalog_entries"]:
        if item["value"] in names:
            catalog = entries.setdefault(item["parent"], {})
            _require(item["value"] not in catalog)
            catalog[item["value"]] = struct.pack("<BI", 0x32, item["ordinal"] + 1)
    graphs = {x["id"]: x["catalog"] for x in native["object_graphs"]}
    for item in native["entity_records"]:
        if item["lead"] != 3 or "inline_body" not in item:
            continue
        tokens = entries.get(graphs[item["object_graph"]], {})
        if len(tokens) != 4:
            continue
        data = bytes.fromhex(item["inline_body"])
        point = _vectors(data, tokens["MRGEPoint"] + tokens["RGEBlocMath"] + b"\x82\x82\x87", 2)
        if point is None or not np.array_equal(point[0].astype(np.float32), center) or point[1].any():
            continue
        frame = _vectors(data, tokens["LocalAxis"] + tokens["TTRSLocalAxis"] + b"\x82\x82\x8a", 3)
        if frame is not None:
            yield point[0], *frame


def _verify_boxes(boxes: list, center: np.ndarray, radius: float, start: np.ndarray,
                  radial: np.ndarray, normal: np.ndarray, rim_mids: list) -> None:
    # For an axis-aligned rim, one patch extends across both sides of
    # the tangent axis. The other stays entirely on the seam side. The
    # first patch's tangent extent and the second's depth identify the same
    # radial direction even when a sampled face box misses the equator.
    tangent = np.cross(start, normal)
    _require(np.max(np.abs(tangent)) == 1 and np.max(np.abs(normal)) == 1)
    if tangent @ radial < 0:
        tangent = -tangent
    tx, depth = float(tangent @ radial), float(-normal @ radial)
    _require(tx > 0 and depth > 0)
    eps = 4 * float(np.spacing(np.float32(np.max(abs(center)) + radius)))
    _require(eps < 1e-4 * radius)
    split = []
    for (mid, half), rim_mid in zip(boxes, rim_mids, strict=True):
        def interval(axis):
            a = (mid - center) @ axis
            h = half @ abs(axis)
            return a - h, a + h

        z0, z1 = interval(start)
        x0, x1 = interval(tangent)
        y0, y1 = interval(-normal)
        _require(abs(z0 + radius) <= eps and abs(z1 - radius) <= eps and abs(y0) <= eps)
        _require(x1 <= radius + eps and y1 <= radius + eps)
        if rim_mid @ tangent < 0:
            _require(-radius - eps <= x0 < -0.9 * radius and y1 > 0.9 * radius)
            split.append((x1, tx))
        else:
            _require(abs(x0) <= eps and x1 > 0.9 * radius)
            split.append((y1, depth))
    (a, x), (b, y) = split
    _require(a > eps and b > eps and abs(a * y - b * x) <= eps)
    _require(0.9 * radius < math.hypot(a, b) <= radius + eps)


def _candidate(model: dict) -> tuple:
    geom = model["geometry"]
    native = model["native"]["catia"]
    _require(model["units"]["length"] == "millimeter")
    solid, = geom["bodies"]
    _require(solid["kind"] == "solid")
    by_id = {}
    for arena in ("curves", "edges", "coedges", "loops", "faces", "surfaces", "vertices", "points"):
        by_id[arena] = {row["id"]: row for row in geom[arena]}
        _require(len(by_id[arena]) == len(geom[arena]))
    curve, = (c for c in geom["curves"] if c["geometry"]["value"]["kind"] == "unknown")
    _require(curve["geometry"]["kind"] == "solved" and
             curve["geometry"]["value"]["record"] == "catia:payload:unknown#brep-stream")
    _require(not any(c["curve"] == curve["id"] for c in geom["procedural_curves"]))
    edge, = (e for e in geom["edges"] if e["carrier"]["curve"] == curve["id"])
    _require("param_range" not in edge["carrier"])
    uses = [u for u in geom["coedges"] if u["edge"] == edge["id"]]
    _require(Counter(u["sense"] for u in uses) == {"forward": 1, "reversed": 1})
    _require(uses[0]["radial_next"] == uses[1]["id"] and uses[1]["radial_next"] == uses[0]["id"])

    def vertex(end):
        point = by_id["vertices"][edge["ends"][end]]["point"]
        return _xyz(by_id["points"][point]["position"])

    surfaces, outer, arcs, ranges = [], [], [], []
    for use in uses:
        loop = by_id["loops"][use["owner_loop"]]
        face = by_id["faces"][loop["face"]]
        _require(face["sense"] == "reversed" and not use["pcurves"])
        _require(face["loops"] == {"kind": "classified", "outer": loop["id"], "inner": []})
        surfaces.append(by_id["surfaces"][face["surface"]])
        ring = loop["boundary"]["coedges"]
        _require(loop["boundary"]["kind"] == "ring" and len(ring) == 2 and use["id"] in ring)
        mate, = (by_id["coedges"][key] for key in ring if key != use["id"])
        _require(mate["owner_loop"] == loop["id"] and mate["sense"] == "forward")
        rim = by_id["edges"][mate["edge"]]
        _require(set(rim["ends"].values()) == set(edge["ends"].values()))
        _require((rim["ends"] == edge["ends"]) == (use["sense"] == "reversed"))
        arcs.append(by_id["curves"][rim["carrier"]["curve"]]["geometry"]["value"])
        ranges.append(rim["carrier"]["param_range"])
        opposite = by_id["coedges"][mate["radial_next"]]
        _require(opposite["edge"] == rim["id"] and opposite["radial_next"] == mate["id"]
                 and opposite["sense"] == "reversed")
        outer.append(opposite)
    rim_loop = by_id["loops"][outer[0]["owner_loop"]]
    plane = by_id["faces"][rim_loop["face"]]
    _require(outer[1]["owner_loop"] == rim_loop["id"] and rim_loop["id"] in plane["loops"]["inner"])
    _require(Counter(rim_loop["boundary"]["coedges"]) == Counter(o["id"] for o in outer))
    plane_value = by_id["surfaces"][plane["surface"]]["geometry"]["value"]
    sphere = surfaces[0]["geometry"]["value"]
    _require(sphere["kind"] == "sphere" and surfaces[0]["geometry"] == surfaces[1]["geometry"])
    _require(all(s["geometry"]["kind"] == "solved" for s in geom["surfaces"]))
    _require(all(s["geometry"]["value"]["kind"] != "unknown" for s in geom["surfaces"]))
    center, radius = _xyz(sphere["center"]), sphere["radius"]
    _require(radius > 0 and math.isfinite(radius))
    _require(arcs[0] == arcs[1] and arcs[0]["kind"] == "circle" and arcs[0]["radius"] == radius
             and arcs[0]["center"] == sphere["center"])
    _require(plane["sense"] == "forward" and plane_value["kind"] == "plane"
             and plane_value["normal"] == arcs[0]["axis"] and plane_value["origin"] == sphere["center"])
    normal, ref = _xyz(arcs[0]["axis"]), _xyz(arcs[0]["ref_direction"])
    _require(np.linalg.norm(normal) == np.linalg.norm(ref) == 1 and normal @ ref == 0)
    _require(np.count_nonzero(normal) == 1 and np.count_nonzero(ref) == 1)
    rim_mids = []
    for low, high in ranges:
        _require(abs(high - low - math.pi) < 1e-12)
        angle = (low + high) / 2
        rim_mids.append(math.cos(angle) * ref + math.sin(angle) * np.cross(normal, ref))
    _require(np.linalg.norm(rim_mids[0] + rim_mids[1]) < 1e-12)
    (origin, equator, axis, radial), = _frames(native, center)
    _require(abs(np.linalg.norm(axis) - 1) < 1e-12 and abs(np.linalg.norm(radial) - 1) < 1e-12
             and abs(axis @ radial) < 1e-12)
    start = np.cross(radial, axis)
    start /= np.linalg.norm(start)
    length = np.linalg.norm(equator - origin)
    _require(np.float32(length) == radius and np.linalg.norm(equator - origin - length * radial) < 1e-10)
    _require(np.count_nonzero(start) == 1 and abs(start @ normal) < 1e-12)
    for use, (low, _) in zip(uses, ranges):
        first = math.cos(low) * ref + math.sin(low) * np.cross(normal, ref)
        expected = start if use["sense"] == "reversed" else -start
        _require(np.linalg.norm(first - expected) < 1e-12)
    for end, sign in (("start", 1), ("end", -1)):
        pole = (origin + sign * length * start).astype(np.float32)
        _require(np.linalg.norm(vertex(end) - pole) < 1e-10)
    boxes = _boxes(native, curve, surfaces, sphere)
    _verify_boxes(boxes, center, radius, start, radial, normal, rim_mids)
    circle = {**arcs[0], "axis": dict(zip("xyz", axis.tolist())), "ref_direction": dict(zip("xyz", start.tolist()))}
    return curve, edge, circle


def recover_spherical_seams(model: dict) -> dict | None:
    """Fill only the uniquely witnessed circle and its interval, atomically."""
    try:
        with np.errstate(over="raise", invalid="raise", divide="raise"):
            curve, edge, circle = _candidate(model)
    except (AttributeError, KeyError, IndexError, TypeError, ValueError, ArithmeticError, struct.error):
        return None
    curve["geometry"]["value"] = circle
    edge["carrier"]["param_range"] = [0.0, math.pi]
    return {"method": "native_spherical_seam", "resolved_carriers": 1, "verified_face_boxes": 2,
            "verified_local_frames": 1}
