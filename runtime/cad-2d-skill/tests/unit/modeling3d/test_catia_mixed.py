"""Proof boundaries for the opt-in mixed CATIA review mode."""

from collections import Counter
import math

import numpy as np
import pytest

from cad_skill_core.modeling3d.catia_mixed import _readback, _sheets, _solid_view


def _fill():
    prefix = "catia:outer-sheet:"

    def xyz(p):
        return dict(zip("xyz", p))

    def key(kind, i=""):
        return f"{prefix}{kind}#10:0" + (f":{i}" if i != "" else "")

    geo = {k: {} for k in ("bodies", "regions", "shells", "faces", "surfaces", "loops", "coedges",
                           "edges", "vertices", "points", "curves")}

    def add(arena, identifier, **fields):
        geo[arena][identifier] = {"id": identifier, **fields}

    add("bodies", "s", kind="solid")
    add("regions", "r", body="s", shells=["h"])
    add("shells", "h", region="r", members=[])
    add("faces", "face", shell="h")
    add("bodies", key("body"), kind="sheet")
    add("regions", key("region"), body=key("body"), shells=[key("shell")])
    add("shells", key("shell"), region=key("region"), members=[])
    add("faces", key("face"), shell=key("shell"), sense="forward", surface=key("surface"),
        loops={"kind": "classified", "outer": key("loop"), "inner": []})
    plane = {"kind": "plane", "origin": xyz([0, 0, 2]), "normal": xyz([0, 0, 1]), "u_axis": xyz([1, 0, 0])}
    add("surfaces", key("surface"), geometry={"kind": "solved", "value": plane})
    add("loops", key("loop"), face=key("face"), boundary={"kind": "ring", "vertex_uses": [],
        "coedges": [key("coedge", i) for i in range(3)]})
    records = [{"byte_offset": 10, "object_graph": "g", "compact_class": {"name": "GSMFill"},
                "definition_schema_selections": [{"name": "Boundary"}]}]
    points = np.array([[0, 0, 2], [1, 0, 2], [0, 1, 2]])
    for i, point in enumerate(points):
        records.extend([{"byte_offset": i, "object_graph": "g", "compact_class": {"name": "2DLine"}},
                        {"byte_offset": i + 3, "object_graph": "g", "entity_id": i, "compact_class": {"name": "2DPoint"}}])
        j = (i + 1) % 3
        length = math.dist(points[i], points[j])
        add("vertices", key("vertex", i), point=key("point", i))
        add("points", key("point", i), position=xyz(point))
        add("coedges", key("coedge", i), owner_loop=key("loop"), edge=key("edge", i),
            radial_next=key("coedge", i), pcurves=[], sense="forward")
        add("edges", key("edge", i), ends={"start": key("vertex", i), "end": key("vertex", j)},
            carrier={"curve": key("curve", i), "param_range": [0, length]})
        line = {"kind": "line", "origin": xyz(point), "direction": xyz((points[j] - point) / length)}
        add("curves", key("curve", i), geometry={"kind": "solved", "value": line}, parameter_range=[0, length])
    model = {"native": {"catia": {"entity_records": records}},
             "model": {"product_definitions": [{"bodies": ["s", key("body")], "occurrences": []}]}}
    report = {"check_report": {"entity_counts": {"native.catia.entity_records": len(records)}}}
    return model, geo, report


def test_native_triangle_has_one_included_fill():
    sheets = _sheets(*_fill())
    (name, normal, area), = sheets.values()
    assert name == "catia:outer-sheet:face#10:0"
    assert np.array_equal(normal, [0, 0, 1])
    assert area == 0.5


@pytest.mark.parametrize("fault", ["unlisted", "coedge", "sense", "line", "moved", "offset", "extra", "owner",
                                   "point", "normal", "boundary", "range", "cross_link", "wrong_graph"])
def test_incomplete_or_mismatched_sheet_is_rejected(fault):
    model, geo, report = _fill()
    records = model["native"]["catia"]["entity_records"]
    edge = next(iter(geo["edges"].values()))
    use = next(iter(geo["coedges"].values()))
    if fault == "unlisted":
        model["model"]["product_definitions"][0]["bodies"].pop()
    elif fault == "coedge":
        use["owner_loop"] = "other"
    elif fault == "sense":
        use["sense"] = "reversed"
    elif fault == "line":
        records[1]["compact_class"]["name"] = "2DCircle"
    elif fault == "moved":
        next(iter(geo["points"].values()))["position"]["x"] = 2e-6
    elif fault == "offset":
        next(iter(geo["points"].values()))["position"]["z"] = 1.9
    elif fault == "extra":
        geo["edges"]["catia:outer-sheet:extra"] = {}
    elif fault == "owner":
        records[0]["compact_class"]["name"] = "Other"
    elif fault == "point":
        records[2]["entity_id"] += 10
    elif fault == "normal":
        next(iter(geo["surfaces"].values()))["geometry"]["value"]["normal"]["z"] = -1
    elif fault == "boundary":
        records[0]["definition_schema_selections"] *= 2
    elif fault == "range":
        edge["carrier"]["param_range"][1] = .9
    elif fault == "cross_link":
        edge["ends"]["start"] = "solid-vertex"
    elif fault == "wrong_graph":
        records[1]["object_graph"] = "other"
    with pytest.raises(ValueError):
        _sheets(model, geo, report)


def test_solid_check_view_has_only_the_connected_product_solid():
    rows = ["ADVANCED_FACE('',(),#12,.T.)", "ADVANCED_FACE('',(),#12,.T.)",
            "CLOSED_SHELL('',(#1))", "MANIFOLD_SOLID_BREP('',#3)", "OPEN_SHELL('',(#2))",
            "SHELL_BASED_SURFACE_MODEL('',(#5))", "GEOMETRIC_SET('',())",
            "ADVANCED_BREP_SHAPE_REPRESENTATION('',(#4),#12)", "SHAPE_REPRESENTATION('',(#6,#7),#12)",
            "SHAPE_REPRESENTATION_RELATIONSHIP('','',#8,#9)", "SHAPE_DEFINITION_REPRESENTATION(#12,#8)",
            "REPRESENTATION_CONTEXT('','')"]
    entities, kinds = {}, {}
    for index, row in enumerate(rows, 1):
        key = f"#{index}"
        entities[key] = row
        kinds.setdefault(row.partition("(")[0], []).append(key)
    report = {"export": {"census": {"counts": Counter(row.partition("(")[0] for row in rows)}}}
    parsed = ("header", entities, kinds, "footer")
    data = _solid_view(parsed, 1, report)
    assert b"#1 = ADVANCED_FACE" in data and b"#2 = ADVANCED_FACE" not in data
    assert b"OPEN_SHELL" not in data and b"MANIFOLD_SOLID_BREP" in data
    entities["#5"] = "OPEN_SHELL('',(#1))"
    with pytest.raises(ValueError):
        _solid_view(parsed, 1, report)


@pytest.mark.parametrize("z", [1, 2])
def test_mixed_readback_requires_separation_and_still_fails_solid_only_validation(tmp_path, z):
    pytest.importorskip("OCP")
    from OCP.BRep import BRep_Builder
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from OCP.TopoDS import TopoDS_Shell
    from OCP.gp import gp_Pnt
    from cad_skill_core.modeling3d.catia_input import _solid_evidence

    points = [(0, 0, z), (1, 0, z), (0, 1, z)]
    builder, shell = BRep_Builder(), TopoDS_Shell()
    builder.MakeShell(shell)
    wire = BRepBuilderAPI_MakePolygon(*(gp_Pnt(*p) for p in points), True).Wire()
    builder.Add(shell, BRepBuilderAPI_MakeFace(wire).Face())
    box = BRepPrimAPI_MakeBox(1, 1, 1).Solid()
    solid, mixed = tmp_path / "solid.step", tmp_path / "mixed.step"
    for path, bodies in ((solid, [box]), (mixed, [box, shell])):
        writer = STEPControl_Writer()
        for entity in bodies:
            writer.Transfer(entity, STEPControl_AsIs)
        writer.Write(str(path))
    with pytest.raises(ValueError, match="open shell"):
        _solid_evidence(mixed)
    evidence = _solid_evidence(solid)
    sheets = {tuple(sorted(points)): ("sheet", np.array([0., 0., 1.]), .5)}
    if z == 1:
        with pytest.raises(ValueError):
            _readback(mixed, sheets, evidence, 0, [6, 12, 8])
        return
    read = _readback(mixed, sheets, evidence, 0, [6, 12, 8])
    assert read["solid_count"] == read["sheet_count"] == 1
    assert read["solid_face_count"] == 6 and read["total_face_count"] == 7
    assert read["sheet_area_mm2"] == pytest.approx(.5)
    assert read["sheets"][0]["distance_to_solid_mm"] == pytest.approx(1.)
    assert read["sheet_min_distance_mm"] == pytest.approx(1.)
    assert read["sheet_within_solid_tolerance"] is False
    assert read["sheet_intersection_classified"] is False
    with pytest.raises(ValueError):
        _readback(mixed, sheets, evidence, 1, [6, 12, 8])
    with pytest.raises(ValueError):
        _readback(mixed, sheets, {**evidence, "volume_mm3": 2.}, 0, [6, 12, 8])
    with pytest.raises(ValueError):
        _readback(mixed, sheets, evidence, 0, [6, 12, 7])
