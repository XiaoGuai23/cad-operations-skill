"""A component mentioned in a note is not the subject of a mechanical part sheet."""
import json

import ezdxf
import pytest

from cad_skill_core.inspection.sheet_review import inspect_sheet
from cad_skill_core.inspection.workflow import review_drawing
from cad_skill_core.revision.post_verify import resolve_effective_dimlfac


def _text(doc, kind, value):
    model = doc.modelspace()
    if kind == "TEXT":
        return model.add_text(value, dxfattribs={"layer": "E-NOTE"})
    if kind == "MTEXT":
        return model.add_mtext(value, dxfattribs={"layer": "A-NOTE"})
    doc.blocks.new("LABEL")
    return model.add_blockref("LABEL", (60, 40)).add_attrib(kind, value, (60, 40))


@pytest.mark.parametrize("discipline,kind,value", [
    ("electrical", "TEXT", "减速器箱体可靠接地"),
    ("electrical", "TEXT", "Bond gearbox housing"),
    ("hvac", "MTEXT", r"设备间通风\P风管不得与减速机壳体碰撞"),
    ("architecture", "MTEXT", "Provide access to reducer housing."),
    ("environmental", "NOTES", "Keep gearbox case above water level"),
    ("civil", "NOTE", "检修时避让减速箱箱体"),
])
def test_incidental_notes_do_not_impose_housing_drawings(tmp_path, discipline, kind, value):
    doc = ezdxf.new("R2018")
    model = doc.modelspace()
    model.add_text("Equipment layout", dxfattribs={"layer": "TITLE"})
    for x in (20, 41):
        model.add_circle((x, 20), 10)
    _text(doc, kind, value)
    path = tmp_path / "drawing.dxf"
    doc.saveas(path)
    spec = {"project": {"name": "Equipment layout", "discipline": discipline}}
    (tmp_path / "drawing-spec.json").write_text(json.dumps(spec), encoding="utf-8")
    review = review_drawing(path)
    assert review["inspection"]["housing"] is False
    assert review["inspection"]["dfm"]["status"] == "not_applicable"
    assert review["status"] == "passed", review["issues"]


@pytest.mark.parametrize("kind,value", [
    ("TEXT", "Reducer housing"),
    ("TEXT", "二级圆柱齿轮减速器下箱体零件图"),
    ("TEXT", "GH-274 Gearbox housing"),
    ("MTEXT", r"Detail A\P减速器箱体"),
    ("TITLE", "Conveyor drive gearbox case, revision A"),
    ("图名", "输送设备减速机箱体（修订版）"),
    ("CAD_TITLEBLOCK", "Custom drive reducer housing (rev. B)"),
])
@pytest.mark.parametrize("spec", [{}, {"project": {"discipline": "electrical"}}])
def test_renamed_housing_title_still_requires_a_complete_part_sheet(kind, value, spec):
    doc = ezdxf.new("R2018")
    if kind == "CAD_TITLEBLOCK":
        doc.appids.add(kind)
        _text(doc, "TEXT", value).set_xdata(kind, [(1000, "TITLEBLOCK_FIELD")])
    else:
        _text(doc, kind, value)
    doc.modelspace().add_circle((20, 20), 12)
    report = inspect_sheet(doc, spec, formal=True, name="drawing.dxf", controlled=False)
    assert report["housing"] is True
    assert {"STRUCTURAL_BASELINE_REQUIRED", "DIMENSION_BASELINE_REQUIRED",
            "VIEW_BASELINE_REQUIRED"} <= {i["code"] for i in report["issues"]}


@pytest.mark.parametrize("name,fields", [
    ("reducer-housing.dxf", {}),
    ("drawing.dxf", {"project": {"name": "Gearbox case", "discipline": "civil"}}),
    ("drawing.dxf", {"geometry": {"parameters": {"part_family": "reducer_housing"}}}),
])
def test_primary_mechanical_identity_ignores_unrelated_notes_and_discipline(name, fields):
    doc = ezdxf.new("R2018")
    _text(doc, "TEXT", "Bond gearbox housing")
    model = doc.modelspace()
    for x, y, w, h in ((10, 100, 80, 60), (10, 10, 80, 50), (120, 100, 50, 60)):
        model.add_lwpolyline([(x, y), (x+w, y), (x+w, y+h), (x, y+h)], close=True)
    report = inspect_sheet(doc, {"discipline": "electrical", **fields}, formal=True,
                           name=name, controlled=False)
    assert report["housing"] is True
    assert set(report["view_bounds"]) == {"front", "top", "left"}


def _box(model, corners, layer):
    x, y, u, v = corners
    return model.add_lwpolyline([(x, y), (u, y), (u, v), (x, v)],
                                close=True, dxfattribs={"layer": layer})


@pytest.mark.parametrize("w,h,left", [(420, 297, 15), (841, 594, 25), (210, 297, 15)])
def test_iso_paper_trim_does_not_relax_the_inner_border(w, h, left):
    doc = ezdxf.new("R2018", units=ezdxf.units.MM)
    model = doc.modelspace()
    inner = (left, 10, w-10, h-10)
    _box(model, (0, 0, w, h), "THIN")
    _box(model, inner, "FRAME")
    overflow = model.add_line((left-1, 30), (left+30, 30), dxfattribs={"layer": "THIN"})
    report = inspect_sheet(doc, {}, formal=True, name="drawing.dxf", controlled=False)
    assert tuple(report["frame"]) == inner
    assert [(i["code"], i["handle"]) for i in report["issues"]] == [
        ("FRAME_OVERFLOW", overflow.dxf.handle)]


@pytest.mark.parametrize("change", [
    "nonstandard", "wrong_layer", "bad_margins", "no_frame", "duplicate", "crossed", "width",
])
def test_only_matching_thin_paper_edge_is_exempt(change):
    doc = ezdxf.new("R2018", units=ezdxf.units.MM)
    model = doc.modelspace()
    inner = (15, 10, 410, 287)
    spec = {}
    if change == "no_frame":
        spec = {"sheet_contract": {"border": inner}}
    else:
        _box(model, inner, "FRAME")
    if change == "duplicate":
        _box(model, (0, 0, 420, 297), "THIN")
    paper = _box(model, (0, 0, 420, 297), "THIN")
    if change == "nonstandard":
        paper.set_points([(0, 0), (421, 0), (421, 297), (0, 297)])
    if change == "crossed":
        paper.set_points([(0, 0), (420, 297), (420, 0), (0, 297)])
    if change == "bad_margins":
        paper.translate(1, 0, 0)
    if change == "width":
        paper.dxf.const_width = 2
    if change == "wrong_layer":
        paper.dxf.layer = "OUTLINE"
    report = inspect_sheet(doc, spec, formal=True, name="bridge.dxf", controlled=False)
    assert [(i["code"], i["handle"]) for i in report["issues"]] == [
        ("FRAME_OVERFLOW", paper.dxf.handle)]


@pytest.mark.parametrize("drawing", ["t_girder_general", "deck_ancillary"])
def test_bridge_dimension_chains_keep_each_span_without_a_collision(tmp_path, drawing):
    from cad_skill_core.civil.bridge_drawings import generate_civil_bridge_dxf

    path = generate_civil_bridge_dxf(drawing, {}, tmp_path)
    review = review_drawing(path, formal=True)
    assert review["status"] == "passed", review["issues"]
    assert review["score"]["grade"] == "S"
    doc = ezdxf.readfile(path)
    dims = list(doc.modelspace().query("DIMENSION"))
    if drawing == "t_girder_general":
        value, count, scale = "6000", 4, 75
    else:
        value, count, scale = "250", 2, 50
        assert any(d.dxf.text == "无粘结层 500" and d.get_measurement()*scale == pytest.approx(500)
                   for d in dims)
    chain = sorted((d for d in dims if d.dxf.text == value), key=lambda d: d.dxf.defpoint2.x)
    assert len(chain) == count
    for d in chain:
        assert resolve_effective_dimlfac(doc, d) == pytest.approx(scale)
        assert d.get_measurement()*scale == pytest.approx(int(value))
    for left, right in zip(chain, chain[1:]):
        assert left.dxf.defpoint3.isclose(right.dxf.defpoint2)


def test_wenchang_wet_joint_keeps_both_dimension_labels(tmp_path):
    from cad_skill_core.civil.bridge_drawings import generate_civil_bridge_dxf

    path = generate_civil_bridge_dxf(
        "rebar_detail", {"preset": "wenchang", "component": "t_girder_flange"}, tmp_path)
    review = review_drawing(path, formal=True)
    assert review["status"] == "passed", review["issues"]
    assert review["score"]["grade"] == "S"
    doc = ezdxf.readfile(path)
    dims = {d.dxf.text: d.get_measurement()*resolve_effective_dimlfac(doc, d)
            for d in doc.modelspace().query("DIMENSION")}
    assert dims["现浇C50湿接缝 400"] == pytest.approx(400)
    assert dims["环形筋搭接 340"] == pytest.approx(340)


@pytest.mark.parametrize("unit,factor", [("mm", 100), ("cm", 10), ("m", 0.1)])
def test_bridge_scale_comes_from_the_view_instead_of_the_label(unit, factor):
    from cad_skill_core.civil.bridge_drawings import _bind_bridge_dimension_scales
    from cad_skill_core.civil.symbols import ViewBox

    doc = ezdxf.new("R2018", units=ezdxf.units.MM)
    model = doc.modelspace()
    _box(model, (0, 0, 420, 297), "FRAME")
    view = ViewBox("view", 30, 40, 100, unit)
    view.register(doc, model, paper_bounds=(20, 35, 100, 60))
    dim = model.add_linear_dim(base=(30, 70), p1=(30, 40), p2=(80, 40), text="12345").dimension
    _bind_bridge_dimension_scales(doc)
    assert resolve_effective_dimlfac(doc, dim) == pytest.approx(factor)
    assert dim.get_measurement()*factor != 12345
    assert dim.dxf.text == "12345"

    other = ViewBox("other", 30, 40, 200, unit)
    other.register(doc, model, paper_bounds=(20, 35, 100, 60))
    with pytest.raises(ValueError, match="unique view scale"):
        _bind_bridge_dimension_scales(doc)


@pytest.mark.parametrize("kind,native_count", [
    ("t_girder_section", 19), ("bearing_layout", 10), ("pier_and_abutment", 12),
])
def test_bridge_partial_widths_and_pedestal_are_true_measured_dimensions(tmp_path, kind, native_count):
    from cad_skill_core.civil.bridge_drawings import generate_civil_bridge_dxf
    from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance

    path = generate_civil_bridge_dxf(kind, {"preset": "wenchang"}, tmp_path)
    doc = ezdxf.readfile(path)
    model = doc.modelspace()
    dims = list(model.query("DIMENSION"))
    assert len(dims) == native_count
    review = run_unified_acceptance(path, tier="delivery", run_native_delivery=False)
    geometry = review["checks_by_id"]["geometry_and_dimension_truth"]
    assert geometry["status"] == "passed", geometry["summary_zh"]
    measured = [round(d.get_measurement() * resolve_effective_dimlfac(doc, d), 6) for d in dims]
    if kind == "t_girder_section":
        assert measured.count(500.0) == 4
        assert {7000, 8000, 9000} <= set(measured)
    elif kind == "pier_and_abutment":
        assert measured.count(480.0) == 2
        assert {40, 1000} <= set(measured)
    else:
        assert 600.0 in measured
        assert any("C40垫石 520×600" in t.dxf.text and "全桥40块" in t.dxf.text
                   for t in model.query("TEXT"))
