"""Identify duplicate A5 surface exports from the pinned CATPart decoder.

Some compact face owners initially fail lookup.  The final CADIR may still
contain the solved surface, plus a second copy from the A5 frame.  Verify the
binding independently before removing an otherwise loose duplicate in STEP.
"""

from __future__ import annotations

from collections import Counter
from hashlib import sha256
import math
from pathlib import Path
import re
import struct

from .step_xcaf import _split_step_entity_args

_UNRESOLVED = re.compile(
    r"Left standard face carrier 0x([0-9a-f]{1,8}) unknown because its class-0x5f record "
    r"is a compact face node or failed counted-owner validation\."
)
_SPLINE = "B_SPLINE_SURFACE_WITH_KNOTS"
_MAX_STEP = 16 * 1024 * 1024


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("Unproven auxiliary surface binding")


def _carriers(report: dict) -> set[str]:
    from .catia_input import _HISTORY_ONLY

    _require(report["decode_report"]["transfer"]["geometry_transferred"] is True)
    _require(all(i["severity"] in {"warning", "info"} for i in report["check_report"]["findings"]))
    _require(all(i["severity"] in {"warning", "info"} for i in report["export"]["losses"]))
    blocked = set()
    for loss in report["decode_report"]["losses"]:
        if loss["severity"] in {"warning", "info"}:
            continue
        code = loss["code"]["value"]
        _require(loss["severity"] == "blocking" and code["namespace"] == "catia")
        if code["code"] in _HISTORY_ONLY:
            continue
        _require(code["code"] == "geometry.unresolved-carriers" and code["kind"] == "geometry_not_transferred")
        match = _UNRESOLVED.fullmatch(loss["message"])
        if match is None:
            raise ValueError("Unsupported unresolved carrier")
        token = match.group(1)
        key = f"cgm-carrier:{int(token, 16):06x}"
        _require(key not in blocked)
        blocked.add(key)
    _require(bool(blocked))
    return blocked


def _xyz(point: dict) -> tuple:
    xyz = tuple(point[key] for key in "xyz")
    _require(all(math.isfinite(v) for v in xyz))
    return xyz


def _signature(value: dict) -> tuple:
    """A clamped polynomial patch has its four corners at the corner poles."""
    _require(value["poles"]["kind"] == "polynomial" and value["normal_reversed"] is False)
    rows = tuple(tuple(_xyz(p) for p in row) for row in value["poles"]["rows"])
    _require(all(len(row) == len(rows[0]) for row in rows))
    knots = []
    for axis, size in zip("uv", (len(rows), len(rows[0]))):
        seq = value[axis + "_knots"]
        _require(value[axis + "_degree"] == 3 and value[axis + "_periodic"] is False)
        _require(len(seq) == size + 4 and all(math.isfinite(t) for t in seq) and sorted(seq) == seq)
        counts = Counter(seq)
        _require(len(counts) >= 2 and counts[seq[0]] == counts[seq[-1]] == 4)
        knots.append((tuple(counts), tuple(counts.values())))
    return rows, *knots


def _match_ring(geo: dict, face: dict, rows: tuple) -> None:
    _require(face["loops"]["kind"] == "classified" and not face["loops"]["inner"])
    loop = geo["loops"][face["loops"]["outer"]]
    _require(loop["face"] == face["id"] and loop["boundary"]["kind"] == "ring")
    vertices = []
    for item in loop["boundary"]["coedges"]:
        use = geo["coedges"][item]
        _require(use["owner_loop"] == loop["id"])
        ends = geo["edges"][use["edge"]]["ends"]
        pair = (ends["start"], ends["end"])
        vertices.append(pair if use["sense"] == "forward" else pair[::-1])
    _require(all(end == after for (_, end), (after, _) in zip(vertices, vertices[1:] + vertices[:1])))
    points = [_xyz(geo["points"][geo["vertices"][v]["point"]]["position"]) for v, _ in vertices]
    # CATIA stores these vertices as binary32. Match at that precision without
    # choosing a distance tolerance or snapping any geometric value.
    corners = [struct.unpack("<3f", struct.pack("<3f", *rows[i][j]))
               for i, j in ((0, 0), (0, -1), (-1, -1), (-1, 0))]
    _require(len(set(corners)) == 4 and all(points.count(p) == 1 for p in corners))
    order = [points.index(p) for p in corners]
    _require(sum(a < b for a, b in zip(order, order[1:] + order[:1])) in (1, 3))


def _geometry(model: dict, report: dict) -> dict:
    counts = report["check_report"]["entity_counts"]
    _require(model["units"]["length"] == "millimeter")
    geom = model["geometry"]
    geo = {}
    for name in ("bodies", "regions", "shells", "faces", "loops", "coedges",
                 "edges", "vertices", "points", "curves", "surfaces"):
        rows = geom[name]
        geo[name] = {item["id"]: item for item in rows}
        _require(len(geo[name]) == len(rows) == counts[name])
    return geo


def _native(model: dict, report: dict) -> set[tuple]:
    geo = _geometry(model, report)
    geom = model["geometry"]
    body, = geom["bodies"]
    region, = geom["regions"]
    shell, = geom["shells"]
    _require(body["kind"] == "solid" and region["body"] == body["id"] and shell["region"] == region["id"])
    _require(all(face["shell"] == shell["id"] for face in geom["faces"]))
    _require(Counter((x["edge"], x["sense"]) for x in geom["coedges"]) ==
             Counter((e, sense) for e in geo["edges"] for sense in ("forward", "reversed")))
    return _signatures(model, report, geo)


def _signatures(model: dict, report: dict, geo: dict) -> set[tuple]:
    blocked = _carriers(report)
    counts = report["check_report"]["entity_counts"]
    geom = model["geometry"]
    for name in ("surfaces", "curves"):
        _require(all(x["geometry"]["kind"] == "solved" and x["geometry"]["value"]["kind"] != "unknown"
                     for x in geom[name]))
    faces = {f["surface"]: f for f in geom["faces"]}
    _require(len(faces) == len(geom["faces"]) and faces.keys() <= geo["surfaces"].keys())
    charts = model["native"]["catia"]["consolidated_a5_charts"]
    by_frame = {f"cgm-a5-surface-frame:{c['carrier_byte_offset']:010d}": c for c in charts}
    _require(len(by_frame) == len(charts) == counts["native.catia.consolidated_a5_charts"] == len(blocked))
    linked, loose = set(), set()
    for surface in geom["surfaces"]:
        sid = surface["id"]
        value = surface["geometry"]["value"]
        if value["kind"] != "nurbs":
            _require(sid in faces)
            continue
        source = surface["source_object"]
        _require(source["format"] == "catia" and not source["instance_path"])
        signature = _signature(value)
        if sid in faces:
            blocked.remove(source["object_id"])
            _match_ring(geo, faces[sid], signature[0])
            linked.add(signature)
        else:
            chart = by_frame.pop(source["object_id"])
            _require(sorted((s["axis"], s["fixed"]) for s in chart["sides"]) ==
                     [(axis, value[axis + "_knots"][i]) for axis in "uv" for i in (0, -1)])
            loose.add(signature)
    _require(not blocked and not by_frame and len(linked) == len(charts) and linked == loose)
    return linked


def _args(rhs: str, kind: str) -> list[str]:
    _require(rhs.startswith(kind + "(") and rhs.endswith(")"))
    return _split_step_entity_args(rhs[len(kind) + 1:-1])


def _items(token: str) -> list[str]:
    refs = _args(token, "")
    _require(bool(refs) and all(re.fullmatch(r"#[1-9]\d*", ref) for ref in refs))
    return refs


def _step_signature(rhs: str, entities: dict) -> tuple:
    args = _args(rhs, _SPLINE)
    _require(len(args) == 13 and args[:3] == ["''", "3", "3"])
    _require(args[4:8] == [".UNSPECIFIED.", ".F.", ".F.", ".U."] and args[-1] == ".UNSPECIFIED.")

    def point(ref):
        _, xyz = _args(entities[ref], "CARTESIAN_POINT")
        return tuple(map(float, _args(xyz, "")))

    rows = tuple(tuple(point(ref) for ref in _items(row)) for row in _args(args[3], ""))
    knots = [(tuple(map(float, _args(args[10 + i], ""))), tuple(map(int, _args(args[8 + i], "")))) for i in (0, 1)]
    return rows, *knots


def _parse(raw: bytes, report: dict) -> tuple:
    # Only the pinned writer's one-record-per-line syntax is eligible. Retain
    # every byte of the solid, its references and all auxiliary curves.
    prefix, data = raw.decode("ascii").split("\nDATA;\n")
    data, suffix = data.split("\nENDSEC;\n")
    _require(suffix.strip() == "END-ISO-10303-21;")
    entities = {}
    kinds = {}
    for line in data.splitlines():
        key, sep, rhs = line.partition(" = ")
        _require(sep and re.fullmatch(r"#[1-9]\d*", key) and key not in entities and rhs.endswith(";"))
        entities[key] = rhs[:-1]
        kinds.setdefault(rhs.partition("(")[0], []).append(key)
    _require(len(entities) == report["written_outputs"][0]["entities"])
    counts = report["export"]["census"]["counts"]
    native = report["check_report"]["entity_counts"]
    for kind, arena in (("ADVANCED_FACE", "faces"),
                        ("EDGE_CURVE", "edges"), ("ORIENTED_EDGE", "coedges"), ("EDGE_LOOP", "loops"),
                        ("VERTEX_POINT", "vertices")):
        _require(len(kinds[kind]) == counts[kind] == native[arena])
    return prefix, entities, kinds, suffix


def _deduplicate(raw: bytes, signatures: set[tuple], report: dict) -> tuple[bytes, int]:
    parsed = _parse(raw, report)
    _, entities, kinds, _ = parsed
    counts = report["export"]["census"]["counts"]
    native = report["check_report"]["entity_counts"]
    for kind, arena in (("MANIFOLD_SOLID_BREP", "bodies"), ("CLOSED_SHELL", "shells")):
        _require(len(kinds[kind]) == counts[kind] == native[arena])
    _require("OPEN_SHELL" not in kinds and "SHELL_BASED_SURFACE_MODEL" not in kinds)
    solid, = kinds["MANIFOLD_SOLID_BREP"]
    shell, = kinds["CLOSED_SHELL"]
    _require(_args(entities[solid], "MANIFOLD_SOLID_BREP")[1] == shell)
    _require(Counter(_items(_args(entities[shell], "CLOSED_SHELL")[1])) == Counter(kinds["ADVANCED_FACE"]))
    return _rewrite(parsed, signatures, report)


def _rewrite(parsed: tuple, signatures: set[tuple], report: dict) -> tuple[bytes, int]:
    prefix, entities, kinds, suffix = parsed
    counts = report["export"]["census"]["counts"]
    group, = kinds["GEOMETRIC_SET"]
    items = _items(_args(entities[group], "GEOMETRIC_SET")[1])
    _require(entities[group] == "GEOMETRIC_SET('',(" + ",".join(items) + "))" and len(items) == len(set(items)))
    splines = set(kinds[_SPLINE])
    duplicates = splines.intersection(items)
    kept = [item for item in items if item not in duplicates]
    _require(kept and all(entities[k].startswith("TRIMMED_CURVE(") for k in kept))
    _require(len(duplicates) == len(signatures) and len(splines) == counts[_SPLINE] == 2 * len(duplicates))
    bound = [_args(entities[f], "ADVANCED_FACE")[2] for f in kinds["ADVANCED_FACE"]]
    _require(Counter(ref for ref in bound if ref in splines) == Counter(splines - duplicates))
    _require(Counter(entities[k] for k in duplicates) == Counter(entities[k] for k in splines - duplicates))
    _require({_step_signature(entities[k], entities) for k in duplicates} == signatures)
    for key, rhs in entities.items():
        if key != group:
            _require(duplicates.isdisjoint(re.findall(r"#\d+", rhs)))
    entities[group] = "GEOMETRIC_SET('',(" + ",".join(kept) + "))"
    body = "\n".join(f"{k} = {v};" for k, v in entities.items() if k not in duplicates)
    return (prefix + "\nDATA;\n" + body + "\nENDSEC;\n" + suffix).encode("ascii"), len(kept)


def _verified_source(source_step: Path, report: dict) -> bytes:
    written, = report["written_outputs"]
    _require(written["kind"] == "cad" and not source_step.is_symlink())
    with source_step.open("rb") as source:
        raw = source.read(_MAX_STEP + 1)
    _require(len(raw) <= _MAX_STEP and sha256(raw).hexdigest() == written["sha256"])
    return raw


def recover_auxiliary_step(model: dict, source_step: Path, output_step: Path, report: dict) -> dict | None:
    """Stage a candidate only. The caller must still validate the complete STEP and its solid geometry."""
    try:
        signatures = _native(model, report)
        raw = _verified_source(source_step, report)
        data, kept = _deduplicate(raw, signatures, report)
    except (AttributeError, KeyError, IndexError, TypeError, ValueError, OverflowError, struct.error):
        return None
    with output_step.open("xb") as stream:
        stream.write(data)
    return {
        "method": "native_a5_duplicate_surfaces",
        "resolved_carriers": len(signatures),
        "removed_duplicate_surfaces": len(signatures),
        "retained_auxiliary_curves": kept,
        "reported_face_count": len(model["geometry"]["faces"]),
        "reported_body_count": 1,
    }
