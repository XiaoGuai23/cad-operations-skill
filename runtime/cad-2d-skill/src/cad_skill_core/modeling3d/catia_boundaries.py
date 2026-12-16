"""Rebuild an omitted solid boundary using a complete native surface and edge graph.

The CGR records supply tags, incidence, directed loops and a separate display
mesh. The STEP carriers must come from CGM, analytic intersections or verified
parametric trims. No faceted substitute and no gluing of nearby endpoints.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

from .catia_auxiliary import _UNRESOLVED
from .catia_cgr import parse_cgr
from .catia_cgr_edges import _table, prefer_native_cones, prefer_native_cylinders, recover_cgr_edges
from .catia_cgr_surfaces import recover_cgr_surfaces
from .catia_offsets import _spline
from .catia_rolling_ball import _reported
from .catia_topology import NativeTopology, STEP_COUNTS, axis, frame, require, xyz

METHOD = "native_cgm_cgr_boundary_graph"
BOUNDARY_LOSS = "topology.boundary-graph-not-emitted"
VERTEX_LOSS = "topology.region-vertices-recovered"


def _check_unbound(report: dict) -> None:
    """Only an isolated set of free vertices with no previously emitted bounds."""
    counts = report["check_report"]["entity_counts"]
    require(not report["check_report"]["findings"])
    require(report["export"]["identity"] == {"kind": "native", "target": "step:ap214"})
    require(all(type(n) is int and n >= 0 for n in counts.values()))
    require(counts["bodies"] == counts["regions"] == counts["shells"] == 1)
    require(counts["product_definitions"] == 1 and not counts["occurrences"])
    require(not any(counts[k] for k in ("faces", "loops", "edges", "coedges", "pcurves", "subds")))
    require(0 < counts["vertices"] == counts["points"] <= 15000)
    require(0 < counts["surfaces_unknown_geometry"] <= 128 and counts["surfaces"] <= 5500)
    require(0 < counts["procedural_surfaces"] <= 64 and 0 < counts["curves"] <= 15000)
    census = report["export"]["census"]["counts"]
    require(not any(census.get(entity) for entity in (*STEP_COUNTS.values(), "OPEN_SHELL",
                                                        "SHELL_BASED_SURFACE_MODEL", "BREP_WITH_VOIDS")))
    omissions = [item for item in report["export"]["losses"] if item["severity"] not in ("info", "warning")]
    item, = omissions
    require(item["severity"] == "error" and item["code"] == {"kind": "namespaced", "value": {
        "code": VERTEX_LOSS, "namespace": "step", "kind": "topology_not_transferred"}})
    require(item["message"] == f"region catia:standard:region#unbound-points retained {counts['vertices']} "
            "vertices as points after their topology was omitted")


def _verify_diagnostics(geo, graph, counts, unresolved, boundary):
    """Both the omitted outer-bound census and the truncated carrier list must agree."""
    require(0 < len(graph["faces"]) <= 5000 and 0 < len(graph["edges"]) <= 15000)
    require(boundary == [f"The B-rep boundary graph was not emitted: {len(graph['faces'])} face outer-bound "
                         "row(s) in 1 group(s) were detected, but native edge endpoint sources assign conflicting vertices."])
    for key, rows in geo.items():
        require(len(rows) == len({r["id"] for r in rows}) == counts[key])
    missing = [s for s in geo["surfaces"] if s["geometry"]["value"].get("kind") == "unknown"]
    require(len(missing) == counts["surfaces_unknown_geometry"])
    expected = (f"The transferred model retains 0 unresolved curve carriers and {len(missing)} unresolved "
                "surface carriers without exact procedural constructions. Surface carriers: "
                f"{_reported([s['id'] for s in missing])}.")
    require(unresolved[0] == expected and len(unresolved[1:]) == min(len(missing), 8))
    for message, item in zip(unresolved[1:], missing[:8], strict=True):
        match = _UNRESOLVED.fullmatch(message)
        require(match and item["source_object"]["object_id"] == f"cgm-carrier:{int(match[1], 16):06x}")


def _original_vertices(geo, graph):
    body, = geo["bodies"]
    region, = geo["regions"]
    shell, = geo["shells"]
    require(body == {"id": "catia:standard:body#unbound-points", "kind": "wire"})
    require(region == {"id": "catia:standard:region#unbound-points", "body": body["id"], "shells": [shell["id"]]})
    require(shell["id"] == "catia:standard:shell#unbound-points" and shell["region"] == region["id"])
    vertex = {v["point"]: v["id"] for v in geo["vertices"]}
    require(len(set(vertex.values())) == len(vertex) == len(geo["vertices"]) == len(graph["vertices"]))
    require(all(v == {"kind": "free_vertex", "id": v["id"]} for v in shell["members"]))
    require(Counter(v["id"] for v in shell["members"]) == Counter(vertex.values()))
    points = _table(geo["points"], "cgm-vertex:")
    require(len(points) == len(geo["points"]) == len(vertex))
    ids = [vertex[points[v["tag"]]["id"]] for v in graph["vertices"]]
    require(len(set(ids)) == len(vertex))
    return ids, points


def _normal_sense(surface, triangles):
    """CADIR face sense is relative to the carrier, loops follow the outward triangles."""
    a, b, c = triangles.transpose(1, 0, 2)
    directions = np.cross(b - a, c - a)
    areas = np.linalg.norm(directions, axis=1)
    require(areas.min() > 0)
    directions /= areas[:, None]
    points = triangles.mean(axis=1)
    kind = surface["kind"]
    if kind == "plane":
        predicted = axis(surface["normal"])
    elif kind == "sphere":
        predicted = points - xyz(surface["center"])
    elif kind in ("cone", "cylinder"):
        d, z = points - xyz(surface["origin"]), frame(surface)[:, 2]
        predicted = d - np.outer(d @ z, z)
        if kind == "cone":
            predicted -= np.outer(np.linalg.norm(predicted, axis=1) * np.tan(surface["half_angle"]), z)
    else:
        require(kind == "nurbs")
        return _spline_sense(surface, points, directions, areas)
    cosine = (predicted * directions).sum(axis=1) / np.linalg.norm(predicted, axis=-1)
    require(np.min(abs(cosine)) > .7 and np.sign(cosine.min()) == np.sign(cosine.max()))
    return bool(cosine[0] > 0)


def _spline_sense(surface, points, directions, areas):
    from OCP.GeomAPI import GeomAPI_ProjectPointOnSurf
    from OCP.gp import gp_Pnt, gp_Vec

    spline = _spline(surface)
    signs = []
    # Pick well-conditioned triangles away from collapsed jet poles.
    for i in np.argsort(areas)[-11:]:
        projected = GeomAPI_ProjectPointOnSurf(gp_Pnt(*points[i]), spline)
        require(projected.NbPoints() > 0 and projected.LowerDistance() < .5)
        u, v = projected.LowerDistanceParameters()
        origin, du, dv = gp_Pnt(), gp_Vec(), gp_Vec()
        spline.D1(u, v, origin, du, dv)
        normal = np.cross(du.Coord(), dv.Coord())
        cosine = normal @ directions[i] / np.linalg.norm(normal)
        require(abs(cosine) > .82)
        signs.append(bool(cosine > 0))
    require(len(set(signs)) == 1)
    return signs[0]


def _sphere_frame(value, face, graph):
    """Choose a new seam outside the patch, preserving center, radius and every trim."""
    pts = np.array([graph["vertices"][i]["xyz"] for loop in face["outward_loops"] for i, _, _ in loop])
    relative = pts - xyz(value["center"])
    mean = relative.mean(axis=0)
    require(np.min(relative @ mean) > 0)
    x = -mean / np.linalg.norm(mean)
    z = np.cross(x, frame(value)[:, 2])
    require(np.linalg.norm(z) > 1e-10)
    z /= np.linalg.norm(z)
    value.update(axis=dict(zip("xyz", z.tolist())), ref_direction=dict(zip("xyz", x.tolist())))


def _refine_vertices(native, graph, points, frames):
    """Retain the double-precision trim only if it encodes the exact cached point."""
    records = native["consolidated_pcurves"]
    pc = {v["id"]: v for v in records}
    require(len(pc) == len(records))
    changed, max_error = {}, 0.
    for row in frames:
        path = pc[row["plane_pcurve"]]["points"]
        ends = [path[-1], path[0]] if row["reversed"] else [path[0], path[-1]]
        for ref, xy in zip(graph["edges"][row["edge"]]["vertices"], ends, strict=True):
            q = points[graph["vertices"][ref]["tag"]]["position"]
            original = np.asarray(graph["vertices"][ref]["xyz"])
            require(np.array_equal(np.float32(xy), original[:2]) and q["z"] == original[2])
            require(ref not in changed or np.array_equal(changed[ref], xy))
            error = float(np.linalg.norm(xy - original[:2]))
            require(error <= 1.e-4)
            max_error = max(max_error, error)
            changed[ref] = xy
            q.update(x=float(xy[0]), y=float(xy[1]))
    return {"checked_vertices": len(changed), "max_binary32_delta_mm": max_error}



def _key(kind, ident):
    return f"catia:standard:{kind}#{ident}"


def _bind_edges(geo, graph, vertices, curves):
    supports = _table(geo["curves"], "cgm-edge-support:")
    require(set(curves) == set(range(len(graph["edges"]))))
    existing = len(supports)
    for i, edge in enumerate(graph["edges"]):
        a, b = edge["vertices"]
        value, bounds = curves[i]
        item = supports.pop(edge["tag"], None)
        if item is None:
            item = {"id": f"catia:bound:curve#{i}"}
            geo["curves"].append(item)
        item["geometry"] = {"kind": "solved", "value": value}
        geo["edges"].append(dict(id=_key("edge", i), carrier=dict(curve=item["id"], param_range=bounds),
                                 ends=dict(start=vertices[a], end=vertices[b])))
    require(not supports)
    return len(graph["edges"]) - existing


def _bind_faces(geo, graph, arrays, vertices, surfaces):
    sources = _table(geo["surfaces"], "cgm-carrier:")
    shell, = geo["shells"]
    shell["members"] = []
    geo["bodies"][0]["kind"] = "solid"
    by_edge = defaultdict(list)
    sphere_count = 0
    for i, face in enumerate(graph["faces"]):
        item = sources.pop(face["tag"])
        if i in surfaces:
            item["geometry"] = {"kind": "solved", "value": surfaces[i]}
        value, key = item["geometry"]["value"], _key("face", i)
        ids = arrays["triangles"][slice(*arrays["face_offsets"][i:i + 2])]
        forward = _normal_sense(value, arrays["xyz"][ids])
        if value["kind"] == "sphere":
            _sphere_frame(value, face, graph)
            sphere_count += 1
        loops = []
        for j, bound in enumerate(face["outward_loops"]):
            lid = _key("loop", f"{i}:{j}")
            loops.append(lid)
            uses, corners = [], []
            for pos, (a, b, k) in enumerate(bound):
                edge = graph["edges"][k]
                require(i in edge["faces"] and edge["vertices"] in ([a, b], [b, a]))
                sense = "forward" if edge["vertices"] == [a, b] else "reversed"
                require((i == edge["forward_face"]) == (sense == "forward"))
                uid = _key("coedge", f"{i}:{j}:{pos}")
                use = dict(id=uid, owner_loop=lid, edge=_key("edge", k), sense=sense, pcurves=[])
                by_edge[k].append(use)
                geo["coedges"].append(use)
                uses.append(uid)
                corners.append(dict(vertex=vertices[b], after=uid, pcurves=[]))
            geo["loops"].append(dict(id=lid, face=key, boundary=dict(kind="ring", coedges=uses, vertex_uses=corners)))
        geo["faces"].append(dict(id=key, shell=shell["id"], surface=item["id"],
                                 sense="forward" if forward else "reversed",
                                 loops=dict(kind="classified", outer=loops[0], inner=loops[1:])))
    require(not sources and len(by_edge) == len(graph["edges"]))
    for first, second in by_edge.values():
        first["radial_next"], second["radial_next"] = second["id"], first["id"]
    return sphere_count


def _merge_frames(geo, native, chart_count):
    """Merge only duplicate A5 slots with one identical, now face-bound carrier."""
    free = {r["id"]: r for r in geo["surfaces"] if r["id"].startswith("catia:freeform:surf#")}
    require(len(free) == chart_count)
    active = {f["surface"] for f in geo["faces"]}
    matches = {}
    for key, row in free.items():
        require(key not in active and row["source_object"]["object_id"].startswith("cgm-a5-surface-frame:"))
        owner, = [r["id"] for r in geo["surfaces"] if r["id"] in active and r["geometry"] == row["geometry"]]
        matches[key] = owner
    require(len(set(matches.values())) == len(matches))
    unknowns = native["unknowns"]
    require(Counter(k for item in unknowns for k in item["links"] if k in free) == Counter(free.keys()))
    for item in unknowns:
        item["links"] = [k for k in item["links"] if k not in free]
    geo["surfaces"] = [s for s in geo["surfaces"] if s["id"] not in free]
    return matches


def _check_topology(model, counts, graph):
    # Only the unused procedural construction slots may remain outside the
    # analytic surface table. They stay in CADIR for the strict re-export.
    geo = model["geometry"]
    active = {f["surface"] for f in geo["faces"]}
    supports = [s for s in geo["surfaces"] if s["id"] in active]
    constructions = {s["surface"]: s["id"] for s in geo["procedural_surfaces"]}
    dormant = {s["id"]: s["geometry"]["value"]["construction"] for s in geo["surfaces"]
               if s["geometry"]["kind"] == "procedural"}
    require(len(constructions) == counts["procedural_surfaces"] and constructions == dormant)
    require(len(active) == len(supports) == len(graph["faces"]))
    view = {**model, "geometry": {**geo, "surfaces": supports}}
    topo = NativeTopology(view, {**counts, "surfaces": len(supports)})
    require(all(topo.curve(e)["kind"] != "unknown" for e in topo.edges.values()))
    require(len({e["carrier"]["curve"] for e in topo.edges.values()}) == counts["edges"])
    require(len({v for e in topo.edges.values() for v in e["ends"].values()}) == len(topo.vertices))
    for key in ("faces", "loops", "coedges", "edges", "curves"):
        geo[key].sort(key=lambda row: row["id"])


def bind_boundaries(model: dict, part: Path, report: dict, unresolved: list, boundary: list):
    """Populate a private CADIR candidate. The caller must re-export and screen it."""
    geo, native = model["geometry"], model["native"]["catia"]
    counts = dict(report["check_report"]["entity_counts"])
    graph, arrays = parse_cgr(part.read_bytes())
    _verify_diagnostics(geo, graph, counts, unresolved, boundary)
    vertices, points = _original_vertices(geo, graph)
    cones, cone_proof = prefer_native_cones(model, graph)
    cylinders, cylinder_proof = prefer_native_cylinders(model, graph)
    analytic, edge_proof = recover_cgr_edges(model, graph, arrays, native_cylinders=cylinders)
    freeform, trims, proof = recover_cgr_surfaces(model, graph, arrays)
    require(len(freeform) == counts["surfaces_unknown_geometry"])
    require(len({**freeform, **cylinders, **cones}) == len(freeform) + len(cylinders) + len(cones))
    require(not analytic.keys() & trims.keys())
    new = _bind_edges(geo, graph, vertices, {**analytic, **trims})
    spheres = _bind_faces(geo, graph, arrays, vertices, {**freeform, **cylinders, **cones})
    merged = _merge_frames(geo, native, len(proof["nurbs"]))
    refined = _refine_vertices(native, graph, points, cylinder_proof["frames"])
    counts.update(faces=len(graph["faces"]), loops=graph["loop_count"], edges=len(graph["edges"]),
                  coedges=2 * len(graph["edges"]), curves=counts["curves"] + new)
    _check_topology(model, counts, graph)
    samples = arrays["xyz"]
    display = dict(volume_mm3=graph["display_volume_mm3"], surface_mm2=graph["display_area_mm2"],
                   bbox_mm=np.r_[samples.min(axis=0), samples.max(axis=0)].tolist(),
                   triangle_count=graph["display_triangle_count"])
    repair = dict(method=METHOD, approximate=True, geometry_equivalence_verified=False,
                  source_sha256=graph["source_sha256"], body_tag=graph["body_tag"], display=display,
                  original_body_kind="wire", original_face_count=0, bound_faces=counts["faces"],
                  resolved_surfaces=len(freeform), analytic_edges=edge_proof, freeform_edge_count=len(trims),
                  bound_edges=counts["edges"], bound_loops=counts["loops"], merged_frames=merged,
                  sphere_frame_changes=spheres, cones=cone_proof, cylinders=cylinder_proof, refined=refined,
                  parametric_carriers=proof, orientation_source=graph["orientation_source"],
                  trim_warning="依据原生 CGM 曲面及内嵌 CGR 的边界和方向重建实体。显示网格来自同一份文件，须独立复核。")
    return counts, repair, (graph, arrays, freeform, proof)


def check_display_metrics(geometry: dict, repair: dict) -> None:
    """An additional same-file consistency check, separate from external references."""
    display = repair["display"]
    limits = {"bbox_delta_mm": .04, "volume_relative": .001, "surface_relative": .001}
    require(geometry["solid_count"] == 1 and len(display["bbox_mm"]) == 6)
    box = np.asarray(geometry["bbox_mm"], dtype=float)
    require(box.shape == (6,) and np.isfinite(box).all())
    differences = {"bbox_delta_mm": float(np.max(abs(box - display["bbox_mm"])))}
    for k, field in (("volume_mm3", "volume_relative"), ("surface_mm2", "surface_relative")):
        require(display[k] > 0 and geometry[k] > 0)
        differences[field] = abs(geometry[k] / display[k] - 1)
    require(all(differences[key] <= limit for key, limit in limits.items()))
    repair["display_metrics"] = dict(status="metrics_match", limits=limits, differences=differences)
