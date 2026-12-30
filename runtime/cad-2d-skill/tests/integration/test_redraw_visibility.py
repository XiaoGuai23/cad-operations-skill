"""Only plotted output can fulfil a full-sheet drawing requirement."""
import json
from pathlib import Path
from types import SimpleNamespace

import ezdxf
import pytest

from cad_skill_core.inspection.sheet_review import inspect_sheet
from cad_skill_core.inspection.workflow import review_drawing
from cad_skill_core.pipeline import PipelineOptions, run_task
from cad_skill_core.reference_review import review_reference
from tests.integration.test_reference_workflow import setup, write


@pytest.fixture(scope="module")
def redraw(tmp_path_factory):
    root = tmp_path_factory.mktemp("visible-redraw")
    files, _, ref = setup(root)
    result = run_task(root, PipelineOptions(run_autocad=False))
    assert result.status == "partial"
    # Review a detached revision against the full, explicit checklist.
    ref["section_labels"] = ["C-C"]
    write(files / "reconstruction.json", ref)
    return Path(result.dxf_path), files / "drawing-spec.json"


def revision(redraw):
    doc = ezdxf.readfile(redraw[0])
    doc.layers.add("Section")
    text = doc.modelspace().add_mtext("C — C", dxfattribs={"layer": "SECTION", "char_height": 2})
    text.set_location((150, 160))
    return doc, text


def review(tmp_path, doc, redraw):
    path = tmp_path / "edited.dxf"
    doc.saveas(path)
    return review_drawing(path, spec_path=redraw[1])


@pytest.mark.parametrize("change", [
    "invisible", "off", "frozen", "no_plot", "transparent", "transparent_layer",
    "defpoints", "block_text", "block_layer", "suppressed", "deleted",
])
def test_unplotted_dimensions_do_not_count_or_match(tmp_path, redraw, change):
    doc, _ = revision(redraw)
    model = doc.modelspace()
    dimensions = list(model.query("DIMENSION"))
    assert len(dimensions) == 9
    first = dimensions[0]
    layer = doc.layers.get(first.dxf.layer)
    if change == "invisible":
        for dim in dimensions:
            dim.dxf.invisible = 1
    elif change == "off":
        layer.off()
    elif change == "frozen":
        layer.freeze()
    elif change == "no_plot":
        layer.dxf.plot = 0
    elif change == "transparent":
        first.transparency = 1
    elif change == "transparent_layer":
        layer.transparency = 1
    elif change == "defpoints":
        first.dxf.layer = "DEFPOINTS"
    elif change == "suppressed":
        first.dxf.text = " "
    elif change == "deleted":
        model.delete_entity(first)
    else:
        label, = doc.blocks.get(first.dxf.geometry).query("TEXT MTEXT")
        if change == "block_text":
            label.dxf.invisible = 1
        else:
            label.dxf.layer = doc.layers.add("NoPlot").dxf.name
            doc.layers.get("NoPlot").dxf.plot = 0
    result = review(tmp_path, doc, redraw)
    assert not result["delivery_allowed"] and result["status"] == "failed"
    assert result["inspection"]["native_dimensions"] == (
        0 if change in {"invisible", "off", "frozen", "no_plot", "transparent_layer"} else 8)
    assert {"MISSING_DIMENSIONS", "REQUIRED_MEASUREMENT_MISSING", "REFERENCE_INCOMPLETE"} <= {
        issue["code"] for issue in result["issues"]}


@pytest.mark.parametrize("change", ["invisible", "off", "frozen", "no_plot"])
def test_unplotted_section_is_missing(tmp_path, redraw, change):
    doc, label = revision(redraw)
    layer = doc.layers.get(label.dxf.layer)
    if change == "invisible":
        label.dxf.invisible = 1
    elif change == "off":
        layer.off()
    elif change == "frozen":
        layer.freeze()
    else:
        layer.dxf.plot = 0
    result = review(tmp_path, doc, redraw)
    assert not result["delivery_allowed"]
    assert any(i["code"] == "REFERENCE_INCOMPLETE" and "C-C" in i["message"] for i in result["issues"])


def test_invisible_mapped_hole_cannot_be_replaced_by_a_different_circle(tmp_path, redraw):
    doc, _ = revision(redraw)
    model = doc.modelspace()
    hole = model.query('CIRCLE[layer=="OUTLINE"]')[0]
    hole.dxf.invisible = 1
    model.add_circle((150, 160), 2, dxfattribs={"layer": hole.dxf.layer})
    result = review(tmp_path, doc, redraw)
    assert not result["delivery_allowed"]
    assert {"VIEW_STRUCTURE_MISSING", "REQUIRED_MEASUREMENT_MISSING", "REFERENCE_INCOMPLETE"} <= {
        i["code"] for i in result["issues"]}


def test_plotted_requirements_allow_nonplot_construction_but_still_detect_damage(tmp_path, redraw):
    doc, label = revision(redraw)
    doc.layers.get(label.dxf.layer).lock()
    locked = review(tmp_path, doc, redraw)
    assert locked["reference"]["reconstruction"]["status"] == "passed"
    assert "LOCKED_CONTENT" in {i["code"] for i in locked["issues"]}
    assert not locked["delivery_allowed"]
    doc.layers.get(label.dxf.layer).unlock()
    doc.layers.add("Construction").dxf.plot = 0
    line = doc.modelspace().add_line((0, 0), (12, 20), dxfattribs={"layer": "Construction"})
    good = review(tmp_path, doc, redraw)
    assert good["status"] == "passed", good["issues"]
    line.dxf.end = line.dxf.start
    bad = review(tmp_path, doc, redraw)
    assert "ABNORMAL_GEOMETRY" in {i["code"] for i in bad["issues"]}


def test_contract_needs_visible_feature_and_view_handle():
    doc = ezdxf.new()
    hole = doc.modelspace().add_circle((25, 30), 4)
    spec = {"sheet_contract": {"features": [{"kind": "circle", "radius": 4}],
                               "views": {"front": [hole.dxf.handle]}}}
    hole.dxf.invisible = 1
    report = inspect_sheet(doc, spec, formal=True, name="part.dxf", controlled=False)
    assert {"MISSING_STRUCTURE", "VIEW_STRUCTURE_MISSING"} <= {i["code"] for i in report["issues"]}
    assert not report["view_bounds"]


@pytest.mark.parametrize("kind", ["text", "mtext"])
def test_declared_note_must_be_printable_even_without_a_view_mapping(kind):
    doc = ezdxf.new()
    layer = doc.layers.add("NOTES")
    add = doc.modelspace().add_text if kind == "text" else doc.modelspace().add_mtext
    add("Note", dxfattribs={"layer": "NOTES"})
    spec = {"geometry": {"entities": [{"kind": kind, "layer": "NOTES", "text": "Note"}]}}
    clean = inspect_sheet(doc, spec, formal=True, name="notes.dxf", controlled=False)
    assert not clean["issues"]
    layer.dxf.plot = 0
    report = inspect_sheet(doc, spec, formal=True, name="notes.dxf", controlled=False)
    assert "MISSING_STRUCTURE" in {i["code"] for i in report["issues"]}


def test_dimension_block_layer_zero_inherits_the_dimension_layer():
    doc = ezdxf.new()
    doc.layers.add("DIM")
    dim = doc.modelspace().add_linear_dim(base=(0, 4), p1=(0, 0), p2=(12, 0), dxfattribs={"layer": "DIM"})
    dim.render()
    label, = doc.blocks.get(dim.dimension.dxf.geometry).query("TEXT MTEXT")
    label.dxf.layer = "0"
    doc.layers.get("0").off()
    spec = {"sheet_contract": {"minimum_dimensions": 1, "required_measurements": [12]}}
    report = inspect_sheet(doc, spec, formal=True, name="part.dxf", controlled=False)
    assert report["native_dimensions"] == 1 and not report["issues"]


def test_hidden_original_dxf_items_still_set_the_baseline():
    source = ezdxf.new()
    model = source.modelspace()
    model.add_text("C-C").dxf.invisible = 1
    model.add_linear_dim(base=(0, 4), p1=(0, 0), p2=(12, 0)).render()
    source.layers.get("0").off()
    spec = SimpleNamespace(requirements=SimpleNamespace(views=["front"]),
                           geometry=SimpleNamespace(view_entity_indices={"front": [0]}))
    ref = dict(source="original.dxf", sha256="a"*64, location="model", visual_review="reviewed",
               views=["front"], minimum_dimensions=0, section_labels=[], unresolved=[])
    output = ezdxf.new()
    output.modelspace().add_circle((0, 0), 10)
    errors = review_reference(json.dumps(ref), {ref["source"]: (ref["sha256"], None)},
                              spec, output, read_dxf=lambda _: source)
    assert errors == ["Native DIMENSION count 0 below reference minimum 1", "Missing section label: C-C"]
