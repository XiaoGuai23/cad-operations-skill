"""Opt-in mixed STEP review for a solid and independent planar CATIA Fill sheets.

The normal solid-only import path must continue to reject this result. The
private solid view below exists solely for strict volume and topology checks.
"""

from __future__ import annotations

from collections import Counter
from hashlib import sha256
import math
from pathlib import Path
import re
import struct

import numpy as np

from .catia_auxiliary import (
    _args, _geometry, _items, _parse, _require, _rewrite, _signatures, _verified_source, _xyz,
)

_SHEET = "catia:outer-sheet:"
_EPS = 1e-6  # Pinned STEP writer's distance uncertainty in millimetres.


def _point(value: dict) -> np.ndarray:
    return np.asarray(_xyz(value), dtype=float)


def _fill_declarations(native, counts):
    """Find Fill features independently of whether the reader emitted sheets."""
    entities = native["entity_records"]
    _require(len(entities) == counts["native.catia.entity_records"])
    catalog = native.get("catalog_entries", ())
    entries = {row["id"] for row in catalog if row["value"] == "GSMFill"}
    declarations = {}
    for entity in entities:
        cls = entity.get("compact_class", {})
        declared = cls.get("name") == "GSMFill"
        if catalog:
            _require(declared == (cls.get("entry") in entries))
        if not declared:
            continue
        offset = entity["byte_offset"]
        _require(type(offset) is int and offset > 0 and offset not in declarations)
        fields = entity["definition_schema_selections"]
        _require(isinstance(fields, list))
        declarations[offset] = [item["name"] for item in fields]
    return declarations


def _check_sheet_inventory(declarations, bodies):
    """Require every declared boundary once, including wholly absent features."""
    tags = []
    for body in bodies:
        match = re.fullmatch(_SHEET + r"body#([1-9][0-9]*):(0|[1-9][0-9]*)", body["id"])
        _require(match is not None)
        tags.append(tuple(map(int, match.groups())))
    _require(set(declarations) == {offset for offset, _ in tags})
    for offset, fields in declarations.items():
        _require(fields and all(name == "Boundary" for name in fields))
        _require(sorted(i for o, i in tags if o == offset) == list(range(len(fields))))
    return tags


def native_fill_inventory(model, report, *, mixed):
    """A feature declaration alone does not prove an active standalone face."""
    counts = report["check_report"]["entity_counts"]
    declarations = _fill_declarations(model["native"]["catia"], counts)
    bodies = model["geometry"]["bodies"]
    _require(len(bodies) == counts["bodies"])
    sheets = [b for b in bodies if b["kind"] == "sheet"]
    if mixed:
        _require(bool(sheets))
        _check_sheet_inventory(declarations, sheets)
    else:
        _require(not sheets and not any(b["id"].startswith(_SHEET) for b in bodies))
    if not declarations:
        return None
    return {
        "status": "retained" if mixed else "unresolved",
        "declared_feature_count": len(declarations),
        "declared_boundary_count": sum(names.count("Boundary") for names in declarations.values()),
        "sheet_body_count": len(sheets),
        "unresolved_feature_offsets": [] if mixed else sorted(declarations),
        "geometry_equivalence_verified": False,
    }


def _triangle(geo, tag, records, point_ids):
    """Match one GSMFill boundary to its 2D lines and to the emitted 3D ring."""
    offset, _ = tag.split(":")
    fill = records[int(offset)]
    graph = fill["object_graph"]

    def key(kind):
        return f"{_SHEET}{kind}#{tag}"

    region = geo["regions"][key("region")]
    shell = geo["shells"][key("shell")]
    face = geo["faces"][key("face")]
    loop = geo["loops"][key("loop")]
    _require(region["body"] == key("body") and region["shells"] == [shell["id"]])
    _require(shell["region"] == region["id"] and not shell["members"] and face["shell"] == shell["id"])
    _require(face["sense"] == "forward" and face["surface"] == key("surface"))
    _require(face["loops"] == {"kind": "classified", "outer": loop["id"], "inner": []})
    _require(loop["face"] == face["id"] and loop["boundary"]["kind"] == "ring")
    plane = geo["surfaces"][face["surface"]]["geometry"]["value"]
    _require(plane["kind"] == "plane")
    origin = _point(plane["origin"])
    normal, axis = _point(plane["normal"]), _point(plane["u_axis"])
    _require(all(abs(np.linalg.norm(x) - 1.) < 1e-12 for x in (normal, axis)) and abs(normal @ axis) < 1e-12)
    ring = loop["boundary"]["coedges"]
    _require(len(set(ring)) == len(ring) == 3 and not loop["boundary"]["vertex_uses"])
    uses = []
    for cid in ring:
        coedge = geo["coedges"][cid]
        _require(coedge["owner_loop"] == loop["id"] and coedge["radial_next"] == cid and not coedge["pcurves"])
        suffix = cid.rsplit(":", 1)[1]
        line = records[int(suffix)]
        _require(line["compact_class"]["name"] == "2DLine" and line["object_graph"] == graph)
        _require(cid == key("coedge") + ":" + suffix and coedge["edge"] == key("edge") + ":" + suffix)
        edge = geo["edges"][coedge["edge"]]
        _require(edge["carrier"]["curve"] == key("curve") + ":" + suffix)
        curve = geo["curves"][edge["carrier"]["curve"]]
        params = curve["parameter_range"]
        value = curve["geometry"]["value"]
        _require(value["kind"] == "line" and params == edge["carrier"]["param_range"])
        start, end = params
        _require(math.isfinite(start) and math.isfinite(end) and end - start > _EPS)
        direction = _point(value["direction"])
        _require(abs(np.linalg.norm(direction) - 1.) < 1e-12)
        pair = []
        for role, t in zip(("start", "end"), params):
            vertex = geo["vertices"][edge["ends"][role]]
            index = vertex["id"].rsplit(":", 1)[1]
            _require(vertex["id"] == key("vertex") + ":" + index and vertex["point"] == key("point") + ":" + index)
            _require((graph, int(index)) in point_ids)
            p = _point(geo["points"][vertex["point"]]["position"])
            _require(abs((p - origin) @ normal) < 1e-10)
            _require(np.linalg.norm(_point(value["origin"]) + t * direction - p) <= _EPS)
            pair.append((vertex["id"], tuple(p)))
        _require(coedge["sense"] in ("forward", "reversed"))
        uses.append(pair if coedge["sense"] == "forward" else pair[::-1])
    _require(all(b == c for (_, b), (c, _) in zip(uses, uses[1:] + uses[:1])))
    points = [p for ((_, p), _) in uses]
    a, b, c = np.asarray(points)
    area = np.cross(b - a, c - a) @ normal / 2
    _require(math.isfinite(area) and area > _EPS)
    return tuple(sorted(points)), (face["id"], normal, area)


def _sheets(model: dict, geo: dict, report: dict) -> dict:
    native = model["native"]["catia"]["entity_records"]
    records = {x["byte_offset"]: x for x in native}
    _require(len(records) == len(native) == report["check_report"]["entity_counts"]["native.catia.entity_records"])
    point_ids = {(x["object_graph"], x["entity_id"]) for x in native
                 if x.get("compact_class", {}).get("name") == "2DPoint"}
    product, = model["model"]["product_definitions"]
    _require(Counter(product["bodies"]) == Counter(geo["bodies"].keys()) and not product["occurrences"])
    solid, = [x for x in geo["bodies"].values() if x["kind"] == "solid"]
    bodies = [x for x in geo["bodies"].values() if x["kind"] == "sheet"]
    size = len(bodies)
    _require(0 < size <= 32 and len(geo["bodies"]) == size + 1)
    _require(len(geo["regions"]) == len(geo["shells"]) == size + 1)
    region, = [x for x in geo["regions"].values() if x["body"] == solid["id"]]
    shell, = [x for x in geo["shells"].values() if x["region"] == region["id"]]
    _require(region["shells"] == [shell["id"]] and not shell["members"])
    _require(sum(f["shell"] == shell["id"] for f in geo["faces"].values()) == len(geo["faces"]) - size > 0)
    for arena, rows in geo.items():
        expected = 3 * size if arena in {"coedges", "edges", "vertices", "points", "curves"} else size
        _require(sum(i.startswith(_SHEET) for i in rows) == expected)
    expected_uses = Counter((edge, sense) for edge in geo["edges"] if not edge.startswith(_SHEET)
                            for sense in ("forward", "reversed"))
    _require(Counter((x["edge"], x["sense"]) for key, x in geo["coedges"].items()
                     if not key.startswith(_SHEET)) == expected_uses)
    _require(all(x["owner_loop"].startswith(_SHEET) == k.startswith(_SHEET)
                 for k, x in geo["coedges"].items()))
    _require(all(x["point"].startswith(_SHEET) == k.startswith(_SHEET)
                 for k, x in geo["vertices"].items()))
    _require(all(x["face"].startswith(_SHEET) == k.startswith(_SHEET)
                 for k, x in geo["loops"].items()))
    _require(all(x["carrier"]["curve"].startswith(_SHEET) == k.startswith(_SHEET) and
                 all(v.startswith(_SHEET) == k.startswith(_SHEET) for v in x["ends"].values())
                 for k, x in geo["edges"].items()))
    declarations = _fill_declarations(model["native"]["catia"], report["check_report"]["entity_counts"])
    tags = _check_sheet_inventory(declarations, bodies)
    sheets = dict(_triangle(geo, f"{o}:{i}", records, point_ids) for o, i in tags)
    _require(len(sheets) == size)
    return sheets


def _solid_view(parsed: tuple, count: int, report: dict) -> bytes:
    """Follow the product's solid dependency graph for a separate strict read."""
    prefix, entities, kinds, suffix = parsed
    census = report["export"]["census"]["counts"]
    for kind, number in (("MANIFOLD_SOLID_BREP", 1), ("CLOSED_SHELL", 1), ("OPEN_SHELL", count),
                         ("SHELL_BASED_SURFACE_MODEL", count)):
        _require(len(kinds[kind]) == census[kind] == number)
    _require(not {"BREP_WITH_VOIDS", "FACE_BASED_SURFACE_MODEL", "MAPPED_ITEM"}.intersection(kinds))
    solid, = kinds["MANIFOLD_SOLID_BREP"]
    shell, = kinds["CLOSED_SHELL"]
    _require(_args(entities[solid], "MANIFOLD_SOLID_BREP")[1] == shell)
    closed = _items(_args(entities[shell], "CLOSED_SHELL")[1])
    faces = []
    shells = []
    for model in kinds["SHELL_BASED_SURFACE_MODEL"]:
        item, = _items(_args(entities[model], "SHELL_BASED_SURFACE_MODEL")[1])
        shells.append(item)
        face, = _items(_args(entities[item], "OPEN_SHELL")[1])
        faces.append(face)
    _require(Counter(shells) == Counter(kinds["OPEN_SHELL"]))
    _require(Counter(closed + faces) == Counter(kinds["ADVANCED_FACE"]))
    root, = kinds["SHAPE_DEFINITION_REPRESENTATION"]
    brep, = kinds["ADVANCED_BREP_SHAPE_REPRESENTATION"]
    rep, = kinds["SHAPE_REPRESENTATION"]
    rel, = kinds["SHAPE_REPRESENTATION_RELATIONSHIP"]
    _require(_args(entities[root], "SHAPE_DEFINITION_REPRESENTATION")[1] == brep)
    _require(_args(entities[rel], "SHAPE_REPRESENTATION_RELATIONSHIP")[2:] == [brep, rep])
    _, objects, context = _args(entities[brep], "ADVANCED_BREP_SHAPE_REPRESENTATION")
    _, extras, context2 = _args(entities[rep], "SHAPE_REPRESENTATION")
    _require(solid in _items(objects) and context == context2)
    _require(Counter(_items(extras)) == Counter(kinds["SHELL_BASED_SURFACE_MODEL"] + kinds["GEOMETRIC_SET"]))
    keep, queue = set(), [root]
    while queue:
        ref = queue.pop()
        if ref not in keep:
            keep.add(ref)
            queue.extend(re.findall(r"#\d+", entities[ref]))
    _require(keep.intersection(kinds["ADVANCED_FACE"]) == set(closed))
    data = "\n".join(f"{k} = {v};" for k, v in entities.items() if k in keep)
    return (prefix + "\nDATA;\n" + data + "\nENDSEC;\n" + suffix).encode("ascii")


def _auxiliary_curves(edges):
    """Compare unchanged wire geometry before and after adding review sheets."""
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.TopoDS import TopoDS

    signatures = Counter()
    for edge in edges:
        curve = BRepAdaptor_Curve(TopoDS.Edge_s(edge))
        first, last = curve.FirstParameter(), curve.LastParameter()
        points = tuple(curve.Value(t).Coord() for t in (first, (first + last) / 2., last))
        _require(all(math.isfinite(x) for p in points for x in p))
        signatures[curve.GetType(), first, last, points] += 1
    return signatures


def _check_round_bounds(edges, rings, profile, points):
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.GeomAbs import GeomAbs_Circle
    from OCP.TopoDS import TopoDS

    center, normal, axis = (np.asarray(profile[k]) for k in ("center", "normal", "u_axis"))
    radii = [profile["outer_radius"]]
    if profile["inner_radius"]:
        radii.append(profile["inner_radius"])
    _require(rings == len(radii) and len(edges) == len(points) == 2 * rings)
    remaining = [center + sign * radius * axis for radius in radii for sign in (-1, 1)]
    for point in points:
        index, = [i for i, candidate in enumerate(remaining) if math.dist(candidate, point) < _EPS]
        remaining.pop(index)
    observed = []
    for edge in edges:
        curve = BRepAdaptor_Curve(TopoDS.Edge_s(edge))
        _require(curve.GetType() == GeomAbs_Circle)
        _require(abs(curve.LastParameter() - curve.FirstParameter() - math.pi) < 1e-8)
        circle = curve.Circle()
        _require(math.dist(circle.Location().Coord(), center) < _EPS)
        _require(math.dist(circle.Axis().Direction().Coord(), normal) < 1e-10)
        observed.append(circle.Radius())
    _require(all(abs(x - y) < _EPS for x, y in zip(sorted(observed), sorted(radii * 2))))


def _readback(path: Path, sheets: dict, evidence: dict, lines: int, topology: list[int],
              *, restored=None, original_curves=None) -> dict:
    from OCP.BRep import BRep_Tool
    from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Check
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps
    from OCP.GeomAbs import GeomAbs_Line, GeomAbs_Plane
    from OCP.TopAbs import (
        TopAbs_EDGE, TopAbs_FACE, TopAbs_FORWARD, TopAbs_SHAPE, TopAbs_SHELL,
        TopAbs_SOLID, TopAbs_VERTEX, TopAbs_WIRE,
    )
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS
    from .catia_input import _region_topology
    from .step_brep import read_step

    def walk(shape, kind, avoid=TopAbs_SHAPE):
        it = TopExp_Explorer(shape, kind, avoid)
        while it.More():
            yield it.Current()
            it.Next()

    shape = read_step(path)
    _require(BRepCheck_Analyzer(shape).IsValid())
    solid, = walk(shape, TopAbs_SOLID)
    _require(_region_topology(solid) == topology)
    _require(BRepCheck_Analyzer(solid).IsValid() and BRepAlgoAPI_Check(solid, True, True).IsValid())
    nsolid = evidence["face_count"]
    _require(len(list(walk(solid, TopAbs_FACE))) == nsolid)
    mass, surface = GProp_GProps(), GProp_GProps()
    BRepGProp.VolumeProperties_s(solid, mass, 1e-7, True)
    BRepGProp.SurfaceProperties_s(solid, surface, 1e-7)
    _require(math.isclose(mass.Mass(), evidence["volume_mm3"], rel_tol=1e-11))
    _require(math.isclose(surface.Mass(), evidence["surface_mm2"], rel_tol=1e-11))
    _require(math.dist(mass.CentreOfMass().Coord(), evidence["centroid_mm"]) < 1e-8)
    _require(len(list(walk(shape, TopAbs_FACE))) == nsolid + len(sheets))
    _require(len(list(walk(shape, TopAbs_SHELL, TopAbs_SOLID))) == len(sheets))
    _require(not list(walk(shape, TopAbs_VERTEX, TopAbs_EDGE)))
    auxiliary = list(walk(shape, TopAbs_EDGE, TopAbs_FACE))
    _require(len(auxiliary) == lines)
    if restored is None:
        _require(all(BRepAdaptor_Curve(TopoDS.Edge_s(e)).GetType() == GeomAbs_Line for e in auxiliary))
    else:
        _require(_auxiliary_curves(auxiliary) == original_curves)
    unmatched = dict(sheets)
    verified, others = [], [solid]
    for item in walk(shape, TopAbs_FACE, TopAbs_SOLID):
        face = TopoDS.Face_s(item)
        _require(BRepCheck_Analyzer(face).IsValid() and BRepAlgoAPI_Check(face, True, True).IsValid())
        adaptor = BRepAdaptor_Surface(face)
        _require(adaptor.GetType() == GeomAbs_Plane and face.Orientation() == TopAbs_FORWARD)
        rings = len(list(walk(face, TopAbs_WIRE)))
        edges = list(walk(face, TopAbs_EDGE))
        points = tuple(sorted({BRep_Tool.Pnt_s(TopoDS.Vertex_s(v)).Coord() for v in walk(face, TopAbs_VERTEX)}))
        if restored and None in unmatched:
            fid, normal, area = unmatched.pop(None)
            _check_round_bounds(edges, rings, restored[fid], points)
        else:
            fid, normal, area = unmatched.pop(points)
            count = 3 if restored is None else len(restored[fid]["points"])
            _require(rings == 1 and len(edges) == len(points) == count)
            _require(all(BRepAdaptor_Curve(TopoDS.Edge_s(e)).GetType() == GeomAbs_Line for e in edges))
        _require(math.dist(adaptor.Plane().Axis().Direction().Coord(), normal) < 1e-12)
        props = GProp_GProps()
        BRepGProp.SurfaceProperties_s(face, props, 1e-7)
        length = GProp_GProps()
        BRepGProp.LinearProperties_s(face, length)
        perimeter = length.Mass()
        _require(math.isfinite(perimeter) and perimeter > _EPS)
        _require(abs(props.Mass() - area) <= perimeter * _EPS)
        for other in others:
            distance = BRepExtrema_DistShapeShape(face, other)
            _require(distance.IsDone() and math.isfinite(distance.Value()) and distance.Value() >= 0.)
            # A native construction disc may rest on a solid. Keep it in its
            # own shell and flag contact. Never infer a successful union.
            if other is not solid or not restored or "outer_radius" not in restored[fid]:
                _require(distance.Value() > _EPS)
            if other is solid:
                gap = distance.Value()
        others.append(face)
        verified.append({"native_face": fid, "type": "plane", "area_mm2": props.Mass(),
                         "distance_to_solid_mm": gap, "self_intersection_check": "passed"})
    _require(not unmatched and len(verified) > 0)
    min_distance = min(s["distance_to_solid_mm"] for s in verified)
    total = nsolid + len(verified)
    return {**evidence, "solid_face_count": nsolid, "face_count": total, "total_face_count": total,
            "sheet_face_count": len(verified), "sheet_count": len(verified), "sheets": verified,
            "sheet_min_distance_mm": min_distance, "sheet_within_solid_tolerance": min_distance <= _EPS,
            "sheet_intersection_classified": False,
            "sheet_area_mm2": sum(s["area_mm2"] for s in verified), "mass_properties_scope": "solid_only",
            "solid_region_topology": topology,
            "self_intersection_check_scope": "individual_solids_and_sheet_faces", "auxiliary_curve_count": lines}


def recover_mixed_step(model: dict, source_step: Path, output_step: Path, report: dict) -> dict | None:
    """Keep every native Fill and auxiliary curve. Only redundant A5 exports may be removed."""
    from .catia_fill_sketch import extract_planar_triangles
    from .catia_input import _solid_evidence

    try:
        geo = _geometry(model, report)
        signatures = _signatures(model, report, geo)
        sheets = _sheets(model, geo, report)
        profiles = extract_planar_triangles(model)
        _require({tuple(sorted(p["points"])): p["native_id"] for p in profiles}
                 == {points: info[0] for points, info in sheets.items()})
        raw = _verified_source(source_step, report)
        parsed = _parse(raw, report)
        check = _solid_view(parsed, len(sheets), report)
        data, kept = _rewrite(parsed, signatures, report)
        _require(kept == len(geo["curves"]) - len(geo["edges"]))
        topology = [sum(not key.startswith(_SHEET) for key in geo[k]) for k in ("faces", "edges", "vertices")]
        solid_path = output_step.with_suffix(".solid-check.step")
        with solid_path.open("xb") as stream:
            stream.write(check)
        evidence = _solid_evidence(solid_path, {"reported_face_count": topology[0], "reported_body_count": 1,
                                                "expected_region_topology": [topology]})
        candidate = output_step.with_suffix(".mixed-check.step")
        with candidate.open("xb") as stream:
            stream.write(data)
        geometry = _readback(candidate, sheets, evidence, kept, topology)
        _require(candidate.read_bytes() == data and solid_path.read_bytes() == check)
    except (AttributeError, KeyError, IndexError, TypeError, ValueError, OverflowError, struct.error):
        return None
    with output_step.open("xb") as stream:
        stream.write(data)
    return {"geometry": geometry, "repair": {
        "method": "native_a5_duplicate_surfaces_with_planar_fills",
        "original_step_sha256": sha256(raw).hexdigest(), "resolved_carriers": len(signatures),
        "removed_duplicate_surfaces": len(signatures), "retained_auxiliary_curves": kept,
        "reported_face_count": len(geo["faces"]), "reported_body_count": len(geo["bodies"]),
        "retained_sheet_count": len(sheets), "solid_readback": "passed",
        "solid_step_sha256": sha256(check).hexdigest(),
        "profiles": profiles, "sketch_readback": "passed",
    }}
