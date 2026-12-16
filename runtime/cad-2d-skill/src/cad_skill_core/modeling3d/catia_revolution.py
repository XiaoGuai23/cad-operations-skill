"""Recover a pair of missing half-revolutions from a signed CATIA profile.

The meridian circle is stored in (radius, height) coordinates. A centre on
the negative side of the axis cannot be represented by a regular torus.
Only the positive-radius trimmed arc is swept. Every exported face is reused.
"""

from __future__ import annotations

from collections import Counter
from io import BytesIO
import math
from pathlib import Path

import numpy as np

from .catia_topology import NativeTopology, axis, frame, require, xyz


def _native_topology(model, report):
    from .catia_auxiliary import _UNRESOLVED
    from .catia_input import _HISTORY_ONLY

    geo = model["geometry"]
    missing = [s for s in geo["surfaces"] if s["geometry"]["value"].get("kind") == "unknown"]
    labels = frozenset(s["id"] for s in missing)
    counts = report["check_report"]["entity_counts"]
    require(len(labels) == len(missing) == counts["surfaces_unknown_geometry"] == 2)
    require(counts["regions"] == counts["bodies"] == 1 and counts["faces"] <= 4096)
    require(report["decode_report"]["transfer"]["geometry_transferred"] is True)
    require(all(x["severity"] in {"info", "warning"} for x in report["check_report"]["findings"]))
    topo = NativeTopology(model, counts, allowed_unknown_surfaces=labels)
    absent = [f for f in topo.faces.values() if f["surface"] in labels]
    require(len(absent) == 2 and {f["surface"] for f in absent} == labels)
    unknown = {k for k, c in topo.curves.items() if c["geometry"]["value"]["kind"] == "unknown"}
    require(len(unknown) == len(geo["procedural_curves"]) == 2)
    require({p["curve"] for p in geo["procedural_curves"]} == unknown)
    for p in geo["procedural_curves"]:
        require(p["definition"]["kind"] == "intersection")
        sides = p["definition"]["context"]["sides"]
        require(len(sides) == 2 and {s["surface"] for s in sides} == labels)

    # Account for every blocking geometry loss and every failed export item.
    records, summaries = [], []
    for loss in report["decode_report"]["losses"]:
        if loss["severity"] in {"info", "warning"}:
            continue
        code = loss["code"]["value"]
        require(loss["severity"] == "blocking" and code["namespace"] == "catia")
        if code["code"] in _HISTORY_ONLY:
            continue
        require(code["code"] == "geometry.unresolved-carriers")
        match = _UNRESOLVED.fullmatch(loss["message"])
        if match:
            records.append(f"cgm-carrier:{int(match.group(1), 16):06x}")
        else:
            summaries.append(loss["message"])
    require(Counter(records) == Counter(s["source_object"]["object_id"] for s in missing))
    summary, = summaries
    require(summary.startswith("The transferred model retains 2 unresolved curve carriers and 2 unresolved surface carriers "))
    require(set(summary.split("Curve carriers: ")[1].split(". Surface carriers: ")[0].split(", ")) == unknown)
    require(set(summary.split("Surface carriers: ")[1].removesuffix(".").split(", ")) == labels)
    errors = [e for e in report["export"]["losses"] if e["severity"] not in {"warning", "info"}]
    require(all(e["severity"] == "error" and e["code"]["value"]["namespace"] == "step" for e in errors))
    codes = Counter(e["code"]["value"]["code"] for e in errors)
    require(codes == {"topology.shell-omitted-outer-face": 2, "topology.region-solid-reduced-to-sheet": 1})
    require(all(any(f" omitted face {f['id']} " in e["message"] for e in errors) for f in absent))
    require(report["export"]["census"]["counts"]["ADVANCED_FACE"] == len(topo.faces) - 2)
    return topo, absent


def _boundaries(topo, absent):
    rings, adjacent, meridians = {}, {}, []
    for face in absent:
        decl = face["loops"]
        require(decl["kind"] == "classified" and not decl["inner"])
        ring = list(topo.ring(decl["outer"]))
        require(len(ring) == 4)
        for _, edge in ring:
            opposite, = (f for f, _ in topo.sides[edge["id"]] if f != face)
            if opposite in absent:
                require(topo.curve(edge)["kind"] == "unknown")
                meridians.append(edge["id"])
                continue
            surface = topo.surface(opposite)
            kind = surface["kind"]
            require(kind in {"torus", "sphere"} and adjacent.setdefault(kind, surface) == surface)
            require(topo.curve(edge)["kind"] == "circle")
            rings.setdefault(kind, []).append(edge)
    require(sorted(Counter(meridians).values()) == [2, 2])
    require(len({topo.edges[k]["carrier"]["curve"] for k in meridians}) == 2)
    require(set(rings) == {"sphere", "torus"})
    for first, second in rings.values():
        require(first["id"] != second["id"] and topo.curve(first) == topo.curve(second))
        require(first["ends"]["start"] == second["ends"]["end"] and first["ends"]["end"] == second["ends"]["start"])
    return adjacent, rings, set(meridians)


def _profile(native, surfaces):
    """Identify the stored meridian and both independently encoded end gaps."""
    torus, sphere = surfaces["torus"], surfaces["sphere"]
    basis = frame(torus)
    origin = xyz(torus["center"])
    require(np.array_equal(basis, frame(sphere)))
    t, = (r for r in native["consolidated_tori"] if r["center"] == origin.tolist()
          and r["major_radius"] == torus["major_radius"] and r["minor_radius"] == torus["minor_radius"])
    s, = (r for r in native["consolidated_spheres"] if r["center"] == xyz(sphere["center"]).tolist()
          and r["radius"] == sphere["radius"])
    for row in (t, s):
        require(np.array_equal([row["direction_x"], row["direction_y"], row["axis"]], basis.T))
    lo, hi = t["major_angular_range"]
    require([lo, hi] == s["azimuth_range"] and abs(hi - lo - math.tau) < 1e-12)
    radial = basis[:, 0] * math.cos(lo) + basis[:, 1] * math.sin(lo)
    z = basis[:, 2]
    # The signed profile frame has its origin on the revolution axis.
    require(np.linalg.norm(np.cross(origin, z)) < 1e-12)
    require(np.linalg.norm(np.cross(xyz(sphere["center"]), z)) < 1e-12)
    profile, = (r for r in native["consolidated_circles"] if r["layout"] == 52
                and r["full_circle"] is False and r["center_pair"][0] < 0)
    radius = profile["radius"]
    offset, height = profile["center_pair"]
    require(0 < -offset < radius and math.isfinite(radius))
    angles = [v / radius for v in profile["range"]]
    mid = math.tau * round(sum(angles) / (2 * math.tau))
    require(mid - math.pi / 2 < angles[0] < angles[1] < mid + math.pi / 2)
    endpoints = [(offset + radius * math.cos(v), height + radius * math.sin(v)) for v in angles]
    require(all(r > 0 for r, _ in endpoints))
    params = [p["payload"]["values"] for p in native["consolidated_parameter_points"]
              if p["payload"]["kind"] == "three_scalars"]
    intervals = []
    for bound in profile["range"]:
        interval, = (values[1:] for values in params if values[0] == bound)
        intervals.append(interval)
    require(intervals[0] == intervals[1])
    start, half = intervals[0]
    require(half > start)

    contacts, gaps = [], []
    for row, angle, size, endpoint in (
        (t, t["minor_angular_range"][0], t["major_radius"], endpoints[0]),
        (s, s["latitude_range"][0], s["radius"], endpoints[1]),
    ):
        r = row["minor_radius"] if row is t else row["radius"]
        contact = (row.get("major_radius", 0) + r * math.cos(angle),
                   float(z @ row["center"]) + r * math.sin(angle))
        contacts.append(contact)
        # Both domain maps share the signed arc's exact station interval.
        # Their targets must independently agree with the neighboring charts.
        relations = [d["data"] for d in native["consolidated_domain_relations"]]
        rel, = (d for d in relations if d["kind"] == "domain24" and d["source"]["kind"] == "affine"
                and np.allclose(d["target_range"], [lo * size, hi * size], rtol=0, atol=1e-11)
                and np.allclose(d["source"]["range"], [start, 2 * half - start], rtol=0, atol=1e-11))
        link = rel["source"]
        require(np.allclose(np.array(link["range"]) * link["scale"] + link["offset"],
                            rel["target_range"], rtol=0, atol=1e-11))
        gap = rel["accuracy"]["signed"]
        require(rel["accuracy"]["closure"] == "repeated" and 0 < gap <= 2e-5)
        require(abs(math.dist(contact, endpoint) - gap) < 1e-11)
        gaps.append(gap)
    return profile, angles, radial, z, contacts, endpoints, gaps


def _validate_rings(topo, rings, seams, radial, z, contacts, endpoints):
    """Match both free circles, their cuts and their four binary32 vertices."""
    signatures, locations = [], {}
    for i, kind in enumerate(("torus", "sphere")):
        pair = rings[kind]
        circle = topo.curve(pair[0])
        center = xyz(circle["center"])
        require(abs(abs(axis(circle["axis"]) @ z) - 1) < 1e-12)
        require(np.linalg.norm(np.cross(center, z)) < 1e-12)
        require(np.array_equal(np.float32(contacts[i]), [circle["radius"], center @ z]))
        for edge in pair:
            a, b = edge["carrier"]["param_range"]
            require(abs(b - a - math.pi) < 1e-12)
            signatures.append((tuple(center), circle["radius"], a, b))
            vertex = edge["ends"]["start"]
            point = topo.vertices[vertex]
            sign = math.copysign(1, point @ radial)
            require(vertex not in locations)
            locations[vertex] = (i, sign)
            # The ring and profile store opposite sides of the same gap.
            require(any(np.array_equal(np.float32(r * radial * sign + h * z), point)
                        for r, h in (contacts[i], endpoints[i])))
    require(len(set(locations.values())) == 4)
    for key in seams:
        (i, a), (j, b) = (locations[v] for v in topo.edges[key]["ends"].values())
        require(i != j and a == b)
    return Counter(signatures)


def _stitch(source, count, boundary, profile, angles, radial, z, gap):
    from OCP.BRep import BRep_Tool
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeSolid, BRepBuilderAPI_Sewing
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepLib import BRepLib
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeRevol
    from OCP.GeomAbs import GeomAbs_Circle
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_SHELL, TopAbs_SOLID
    from OCP.TopExp import TopExp, TopExp_Explorer
    from OCP.TopTools import TopTools_IndexedDataMapOfShapeListOfShape
    from OCP.TopoDS import TopoDS
    from OCP.gp import gp_Ax1, gp_Ax2, gp_Circ, gp_Dir, gp_Pnt

    require(not TopExp_Explorer(source, TopAbs_SOLID).More() and BRepCheck_Analyzer(source).IsValid())
    incidence = TopTools_IndexedDataMapOfShapeListOfShape()
    TopExp.MapShapesAndAncestors_s(source, TopAbs_EDGE, TopAbs_FACE, incidence)
    free = Counter()
    for i in range(1, incidence.Extent() + 1):
        edge = TopoDS.Edge_s(incidence.FindKey(i))
        number = incidence.FindFromIndex(i).Size()
        require(number <= 2)
        if number != 1 or BRep_Tool.Degenerated_s(edge):
            continue
        curve = BRepAdaptor_Curve(edge)
        require(curve.GetType() == GeomAbs_Circle)
        circle = curve.Circle()
        free[circle.Location().Coord(), circle.Radius(), curve.FirstParameter(), curve.LastParameter()] += 1
    require(free == boundary)

    # Do not cut, merge or approximate faces. Only the four verified open
    # semicircles and two new meridians can participate in sewing.
    sewing = BRepBuilderAPI_Sewing(gap, True, True, False, False)
    faces = TopExp_Explorer(source, TopAbs_FACE)
    transferred = 0
    while faces.More():
        sewing.Add(faces.Current())
        transferred += 1
        faces.Next()
    require(transferred == count - 2)
    offset, height = profile["center_pair"]
    for direction in (radial, -radial):
        origin = gp_Pnt(*(offset * direction + height * z))
        plane = gp_Ax2(origin, gp_Dir(*np.cross(direction, z)), gp_Dir(*direction))
        arc = BRepBuilderAPI_MakeEdge(gp_Circ(plane, profile["radius"]), *angles).Edge()
        sweep = BRepPrimAPI_MakeRevol(arc, gp_Ax1(gp_Pnt(), gp_Dir(*z)), math.pi, True)
        require(sweep.IsDone() and sweep.Shape().ShapeType() == TopAbs_FACE)
        sewing.Add(sweep.Shape())
    sewing.Perform()
    shell = sewing.SewedShape()
    require(sewing.NbFreeEdges() == sewing.NbMultipleEdges() == sewing.NbDeletedFaces() == 0)
    require(shell.ShapeType() == TopAbs_SHELL and BRepCheck_Analyzer(shell).IsValid())
    solid = BRepBuilderAPI_MakeSolid(TopoDS.Shell_s(shell)).Solid()
    require(BRepLib.OrientClosedSolid_s(solid) and BRepCheck_Analyzer(solid).IsValid())
    return solid


def _write(source, solid, output, expected_aux):
    from OCP.BRep import BRep_Builder
    from OCP.Message import Message_Fail, Message_Messenger, Message_PrinterOStream
    from OCP.STEPCAFControl import STEPCAFControl_Writer
    from OCP.STEPControl import STEPControl_AsIs
    from OCP.StepData import StepData_StepWriter
    from OCP.TCollection import TCollection_ExtendedString
    from OCP.TDocStd import TDocStd_Document
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS_Compound
    from OCP.XCAFDoc import XCAFDoc_DocumentTool

    builder, shape = BRep_Builder(), TopoDS_Compound()
    builder.MakeCompound(shape)
    builder.Add(shape, solid)
    loose = TopExp_Explorer(source, TopAbs_EDGE, TopAbs_FACE)
    count = 0
    while loose.More():
        builder.Add(shape, loose.Current())
        count += 1
        loose.Next()
    require(count == expected_aux)
    # A generic compound transfer expands every auxiliary edge into an
    # assembly occurrence. Bind all the geometry to one product definition.
    doc = TDocStd_Document(TCollection_ExtendedString("MDTV-XCAF"))
    tool = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
    tool.AddShape(shape, False)
    caf = STEPCAFControl_Writer()
    writer = caf.ChangeWriter()
    process = writer.WS().TransferWriter().FinderProcess()
    process.SetMessenger(Message_Messenger(Message_PrinterOStream(Message_Fail)))
    require(caf.Transfer(doc, STEPControl_AsIs))
    # Keep the original floating point precision of trim parameters. A
    # 12-digit writer can move a spherical pole beyond the surface domain.
    data = StepData_StepWriter(writer.Model())
    data.FloatWriter().SetFormat("%.16E")
    data.SendModel(writer.WS().Protocol())
    raw = BytesIO()
    require(data.Print(raw))
    require(b"USAGE_OCCURRENCE" not in raw.getvalue().upper())
    with output.open("xb") as stream:
        stream.write(raw.getbuffer())
    from .step_brep import read_step

    loose = TopExp_Explorer(read_step(output), TopAbs_EDGE, TopAbs_FACE)
    while loose.More():
        count -= 1
        loose.Next()
    require(count == 0)
    return expected_aux


def recover_revolution_step(model: dict, source_step: Path, output_step: Path, report: dict) -> dict | None:
    """Rebuild only a uniquely bound two-sided signed circular profile."""
    from .step_brep import read_step

    if not model.get("native", {}).get("catia", {}).get("consolidated_spheres"):
        return None
    topo, absent = _native_topology(model, report)
    surfaces, rings, seams = _boundaries(topo, absent)
    arc, angles, radial, z, contacts, endpoints, gaps = _profile(model["native"]["catia"], surfaces)
    boundary = _validate_rings(topo, rings, seams, radial, z, contacts, endpoints)
    source = read_step(source_step)
    solid = _stitch(source, len(topo.faces), boundary, arc, angles, radial, z, max(gaps))
    aux = _write(source, solid, output_step, report["export"]["census"]["counts"].get("TRIMMED_CURVE", 0))
    return {
        "method": "native_revolution", "resolved_carriers": 4, "profile": arc["id"],
        "restored_faces": sorted(f["id"] for f in absent), "restored_meridians": sorted(seams),
        "retained_face_count": len(topo.faces) - 2, "native_closure_gaps_mm": gaps,
        "transferred_auxiliary_edges": aux, "length_unit": "millimeter",
        "metadata_not_preserved": ["product_names", "face_styles", "presentation", "design_history", "PMI"],
    }
