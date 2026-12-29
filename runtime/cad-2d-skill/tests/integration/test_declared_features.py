"""Design declarations are independent of the primitives the writer received."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

import ezdxf
import pytest

from cad_skill_core.inspection.sheet_review import inspect_sheet
from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance
from cad_skill_core.pipeline import run_task


FIXTURE = Path(__file__).parents[1] / "fixtures/reducer_housing/drawing-spec.json"


def housing(tmp_path, hole=None):
    raw = json.loads(FIXTURE.read_bytes())
    if hole:
        raw["geometry"]["holes"] = [hole]
    target = tmp_path / "input"
    target.mkdir()
    (target / "project.md").write_text("Housing", encoding="utf-8")
    (target / "drawing-spec.json").write_text(json.dumps(raw), encoding="utf-8")
    result = run_task(tmp_path)
    assert result.status == "partial" and result.dxf_path
    return result.dxf_path, raw


def inspect(doc, raw):
    return inspect_sheet(doc, raw, formal=True, name="part.dxf", controlled=False)["issues"]


def test_missing_housing_hole_without_feature_graph_blocks_delivery(tmp_path):
    path, _ = housing(tmp_path, dict(diameter=8.5, center=[76, 41], owner_view="front"))
    report = run_unified_acceptance(path, tier="delivery", run_native_delivery=False)
    flow = report["workflow"]
    assert not report["delivery_allowed"] and not flow["delivery_allowed"]
    assert flow["status"] == "failed"
    assert "DECLARED_FEATURE_MISSING" in {f["code"] for f in flow["issues"]}


def test_line_based_housing_views_cannot_borrow_each_others_holes(tmp_path):
    path, raw = housing(tmp_path)
    doc = ezdxf.readfile(path)
    geo = raw["geometry"]
    geo["holes"] = [dict(diameter=6, center=[8, 8], owner_view="俯视图")]
    params = geo["parameters"]
    hole = dict(kind="circle_hole", center_mm=[56, 58], diameter_mm=36)
    params["feature_expectations"] = [hole]
    assert not inspect(doc, raw)
    for wrong in [dict(diameter_mm=6, center_mm=[8, 8]), dict(center_mm=[55, 58])]:
        params["feature_expectations"] = [{**hole, **wrong}]
        assert "DECLARED_FEATURE_MISSING" in {i["code"] for i in inspect(doc, raw)}
    params["feature_expectations"] = [hole, hole]
    assert "DECLARED_FEATURE_MISSING" in {i["code"] for i in inspect(doc, raw)}
    params["feature_expectations"] = [hole]
    geo["holes"][0]["owner_view"] = "front"
    assert "DECLARED_FEATURE_MISSING" in {i["code"] for i in inspect(doc, raw)}


def plate(*, gap=0):
    """Front view shifted from its source origin, plotted at 1:2."""
    raw = json.loads(FIXTURE.read_bytes())
    raw["project"]["name"] = "Plate"
    raw["sheet"]["scale"] = "1:2"
    raw["requirements"]["views"] = ["front"]
    raw["dimensions"] = []
    doc = ezdxf.new("R2018", units=ezdxf.units.MM)
    model = doc.modelspace()
    entities = []
    def place(xy):
        return 120 + xy[0] / 2, 90 + xy[1] / 2
    def line(a, b, layer="OUTLINE"):
        entities.append(dict(kind="line", source_id="native", layer=layer, start=a, end=b))
        model.add_line(place(a), place(b), dxfattribs=dict(layer=layer))
    corners = [(-10, -10), (70, -10), (70, 40), (-10, 40)]
    for start, end in zip(corners, corners[1:] + corners[:1]):
        line(start, end)
    line((0, 0), (10, 0), "CENTER")
    for start, end in ((320, 140), (140, 320-gap)):
        entities.append(dict(kind="arc", layer="OUTLINE", source_id="native",
                             center=[5, 0], radius=3, start_angle=start, end_angle=end))
        model.add_arc(place((5, 0)), 1.5, start, end, dxfattribs=dict(layer="OUTLINE"))
    raw["geometry"] = dict(entities=entities, view_entity_indices={"front": list(range(len(entities)))})
    return doc, raw


def test_scaled_shifted_hole_needs_a_complete_printable_circle():
    for gap in (0, 1):
        doc, raw = plate(gap=gap)
        geo = raw["geometry"]
        geo["holes"] = [{"center": [5, 0], "diameter": 6}]
        geo["parameters"] = {"feature_expectations": [
            {"kind": "circle_hole", "center_mm": [15, 10], "diameter_mm": 6}]}
        if gap:
            assert "DECLARED_FEATURE_MISSING" in {i["code"] for i in inspect(doc, raw)}
        else:
            assert not inspect(doc, raw)
            doc.modelspace()[-1].dxf.invisible = 1
            assert "DECLARED_FEATURE_MISSING" in {i["code"] for i in inspect(doc, raw)}


@pytest.mark.parametrize("key, row", [
    ("centerlines", dict(start=[10, 0], end=[0, 0])),
    ("profiles", dict(kind="line", start=[-10, -10], end=[70, -10])),
])
def test_declared_line_is_compared_in_its_own_layer_and_view(key, row):
    doc, raw = plate()
    raw["geometry"][key] = [deepcopy(row)]
    assert not inspect(doc, raw)
    raw["geometry"][key][0]["end"][0] += 1
    assert "DECLARED_FEATURE_MISSING" in {i["code"] for i in inspect(doc, raw)}


@pytest.mark.parametrize("key, row", [
    ("holes", {"diameter": 6}),
    ("holes", {"center": [5, 0], "diameter": 6, "owner_view": "rear"}),
    ("profiles", {"name": "spline body"}),
    ("sections", {"label": "A-A"}),
    ("centerlines", {"id": "axis"}),
])
def test_unverifiable_obligations_are_not_accepted_by_default(key, row):
    doc, raw = plate()
    raw["geometry"][key] = [row]
    assert any(i["code"] == "DECLARED_FEATURE_UNVERIFIED" and i["severity"] == "pending"
               for i in inspect(doc, raw))
