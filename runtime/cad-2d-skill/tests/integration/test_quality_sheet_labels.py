"""Check only placed content, retaining source handles and sheet placement."""
import json

import ezdxf
import pytest
from ezdxf.enums import TextEntityAlignment

from cad_skill_core.dxf_safety import DXFBombError
from cad_skill_core.inspection import sheet_labels
from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance


_TITLE = {"required_title_fields": [{"label": "ID", "value": "A12"}]}
_ZONE = {"model_inner_border_mm": [0, 0, 300, 200], "model_titleblock_zone_mm": [180, 10, 290, 60]}
_AUDIT = {"require_declared_layers": True, "reject_damaged_text": True}


def _inspect(tmp_path, doc, settings, expected):
    path = tmp_path / "candidate.dxf"
    rules = tmp_path / "project.json"
    doc.saveas(path)
    original = path.read_bytes()
    rules.write_text(json.dumps({"schema": "cad-drawing-quality/v1", **settings}), encoding="utf8")
    report = run_unified_acceptance(path, quality_rules=rules, run_native_delivery=False)
    assert path.read_bytes() == original
    quality = report["checks_by_id"]["drawing_quality"]
    assert quality["status"] == expected, quality["evidence"]
    assert report["status"] == expected, report["summary"]
    return quality["evidence"]


@pytest.mark.parametrize("case", [
    "titlezone", "hidden_title", "title_off", "title_attroff", "frozen", "no_plot", "hidden_parent",
    "transparent_text", "transparent_layer",
])
def test_unprinted_and_misplaced_identifiers_do_not_satisfy_title(tmp_path, case):
    doc = ezdxf.new(units=4)
    layer = doc.layers.add("TAG")
    settings = dict(_TITLE)
    if case == "titlezone":
        settings.update(_ZONE)
    if case == "title_off":
        layer.off()
    if case == "frozen":
        layer.freeze()
    if case == "no_plot":
        layer.dxf.plot = 0
    if case == "transparent_layer":
        layer.transparency = 1.0
    if case == "title_attroff":
        doc.blocks.new("TAGBLOCK")
        ref = doc.modelspace().add_blockref("TAGBLOCK", (0, 0))
        label = ref.add_attrib("ID", "A12", (10, 20), dxfattribs={"flags": 1})
    elif case == "hidden_parent":
        label = doc.blocks.new("TAGBLOCK").add_text("ID A12")
        label.dxf.layer = "TAG"
        doc.modelspace().add_blockref("TAGBLOCK", (0, 0), dxfattribs={"invisible": 1})
    else:
        label = doc.modelspace().add_text("ID A12", dxfattribs={"layer": "TAG"}).set_placement((10, 20))
        if case == "hidden_title":
            label.dxf.invisible = 1
        if case == "transparent_text":
            label.transparency = 1.0
    doc.layout().add_text("ID A12")  # A different sheet cannot supply the evidence.
    evidence = _inspect(tmp_path, doc, settings, "failed")
    finding, = evidence["findings"]
    assert finding["code"] == "missing_title_field_value"
    rejected, = finding["excluded"]
    assert rejected["handle"] == label.dxf.handle
    assert rejected["reason"] == ("outside_titleblock_zone" if case == "titlezone" else "not_plottable_title")


@pytest.mark.parametrize("case, code", [
    ("nested_layer", "undeclared_layer"), ("nested_text", "damaged_text"),
    ("attribute", "damaged_text"), ("dimension", "damaged_text"),
])
def test_reports_reference_and_leaf_handles_for_used_blocks(tmp_path, case, code):
    doc = ezdxf.new(units=4)
    leaf = doc.blocks.new("LEAF")
    parent = doc.blocks.new("SHEET")
    ref = parent.add_blockref("LEAF", (2, 3))
    path = [ref.dxf.handle]
    if case == "dimension":
        dim = leaf.add_linear_dim(base=(0, 5), p1=(0, 0), p2=(20, 0))
        dim.render()
        path.append(dim.dimension.dxf.handle)
        label = doc.blocks.get(dim.dimension.dxf.geometry).add_mtext("AB�")
    elif case == "attribute":
        label = ref.add_attrib("NAME", "A�B", (10, 20))
    elif case == "nested_text":
        label = leaf.add_text("A�B")
    else:
        label = leaf.add_text("good", dxfattribs={"layer": "MISSING"})
    outside = doc.blocks.new("UNUSED")
    outside.add_text("�", dxfattribs={"layer": "GHOST"})
    doc.layers.add("SHEET")
    refs = [doc.layout().add_blockref("SHEET", (x, 0), dxfattribs={"layer": "SHEET"}) for x in (0, 50)]
    evidence = _inspect(tmp_path, doc, _AUDIT, "failed")
    assert len(evidence["findings"]) == 2
    for item, root in zip(evidence["findings"], refs):
        assert item["code"] == code and item["layout"] == "Layout1"
        assert item["layer"] == ("MISSING" if case == "nested_layer" else "SHEET")
        assert item["instance_path"] == [root.dxf.handle, *path, label.dxf.handle]


@pytest.mark.parametrize("attribute", [False, True])
def test_title_layer_and_anchor_follow_insert_transform_exactly_once(tmp_path, attribute):
    doc = ezdxf.new(units=4)
    doc.layers.add("TITLE")
    leaf = doc.blocks.new("LEAF", base_point=(1, 2))
    sheet = doc.blocks.new("BORDER")
    inner = sheet.add_blockref("LEAF", (20, 0), dxfattribs={"rotation": 90, "xscale": 2, "yscale": 2})
    if attribute:
        label = inner.add_attrib("id", "A12", (10, 0), dxfattribs={"height": 0.5})
    else:
        label = leaf.add_text("ID A12", height=0.5).set_placement((1, 7))
    outer = doc.modelspace().add_blockref(
        "BORDER", (220, 10), dxfattribs={"rotation": 90, "xscale": 3, "yscale": 3, "layer": "TITLE"},
    )
    doc.appids.add("CAD_TITLEBLOCK")
    outer.set_xdata("CAD_TITLEBLOCK", [(1000, "TB_FIELD")])
    settings = {**_ZONE, **_AUDIT, "required_title_fields": [{"label": "ID", "value": "A12", "layer": "title"}]}
    evidence = _inspect(tmp_path, doc, settings, "passed")
    hit, = evidence["observations"]["title_fields"][0]["matches"]
    assert hit["layer"] == "TITLE"
    assert hit["instance_path"] == [outer.dxf.handle, inner.dxf.handle, label.dxf.handle]
    assert hit["anchors_mm"][0] == pytest.approx([220, 40])


def test_array_cells_are_distinct_and_unused_definitions_are_ignored(tmp_path):
    doc = ezdxf.new(units=4)
    doc.layers.add("TITLE")
    doc.blocks.new("UNUSED").add_text("ID �", dxfattribs={"layer": "MISSING"})
    label = doc.blocks.new("LABEL").add_mtext("ID A12")
    ref = doc.modelspace().add_blockref(
        "LABEL", (100, 35), dxfattribs={"layer": "TITLE", "column_count": 2, "column_spacing": 100},
    )
    doc.appids.add("CAD_TITLEBLOCK")
    ref.set_xdata("CAD_TITLEBLOCK", [(1000, "TB_FIELD")])
    evidence = _inspect(tmp_path, doc, {**_TITLE, **_ZONE, **_AUDIT}, "passed")
    row, = evidence["observations"]["title_fields"]
    assert row["matches"][0]["instance_path"] == [ref.dxf.handle + "[0,1]", label.dxf.handle]
    assert row["matches"][0]["anchors_mm"] == [[200, 35]]
    assert row["excluded"][0]["anchors_mm"] == [[100, 35]]


def test_alignment_point_and_paper_space_are_resolved_independently(tmp_path):
    doc = ezdxf.new(units=4)
    doc.layers.add("TITLE")
    label = doc.modelspace().add_text("ID A12", dxfattribs={"layer": "TITLE"})
    label.set_placement((210, 35), align=TextEntityAlignment.MIDDLE_CENTER)
    label.dxf.insert = (0, 0)
    block = doc.blocks.new("BORDER")
    block.add_attdef("ID", (10, 10), text="wrong")  # A template is not an instance.
    ref = doc.layout().add_blockref("BORDER", (1, 2))
    ref.add_attrib("ID", "P99", (11, 12))
    settings = {**_ZONE, "required_title_fields": [
        {"label": "ID", "value": "A12"}, {"label": "ID", "value": "P99", "layout": "Layout1"},
    ]}
    model, paper = _inspect(tmp_path, doc, settings, "passed")["observations"]["title_fields"]
    assert model["matches"][0]["anchors_mm"] == [[210, 35]]
    assert len(paper["matches"]) == 1 and paper["matches"][0]["value"] == "P99"


@pytest.mark.parametrize("units", [0, 6])
def test_model_zone_does_not_guess_millimetres(tmp_path, units):
    doc = ezdxf.new(units=units)
    doc.modelspace().add_text("ID A12", height=0.002).set_placement((0.21, 0.035))
    # Visual containment remains unverified for non-mm drawings.
    evidence = _inspect(tmp_path, doc, {**_TITLE, **_ZONE}, "pending_confirmation")
    row, = evidence["observations"]["title_fields"]
    if units == 0:
        assert not row["matches"]
        assert row["excluded"][0]["reason"] == "unknown_drawing_units"
    else:
        assert row["matches"][0]["anchors_mm"][0] == pytest.approx([210, 35])


def test_walk_guards_cycles_through_dimension_blocks_and_cumulative_limits(monkeypatch):
    doc = ezdxf.new(units=4)
    leaf = doc.blocks.new("LOOP")
    ref = doc.modelspace().add_blockref("LOOP", (0, 0))
    dim = leaf.add_linear_dim(base=(0, 5), p1=(0, 0), p2=(20, 0))
    dim.dimension.dxf.geometry = "loop"

    def walk():
        return list(sheet_labels.iter_sheet_entities(doc, title_layouts=set(), audit_all=True))

    with pytest.raises(DXFBombError, match="Cyclic"):
        walk()
    dim.dimension.dxf.geometry = ""
    ref.dxf.column_count = 3
    ref.dxf.column_spacing = 10
    monkeypatch.setattr(sheet_labels, "DEFAULT_MAX_DXF_ENTITIES", 4)
    with pytest.raises(DXFBombError, match="expanded"):
        walk()
    monkeypatch.setattr(sheet_labels, "DEFAULT_MAX_INSERT_ARRAY_CELLS", 2)
    with pytest.raises(DXFBombError, match="MINSERT"):
        walk()
