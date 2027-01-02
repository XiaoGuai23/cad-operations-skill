"""Adversarial, read-only engineering sheet checks, including reachable blocks."""
import json

import ezdxf
import pytest

from cad_skill_core.inspection.engineering_style import inspect_engineering_style


def sheet():
    doc = ezdxf.new("R2018")
    doc.layers.add("图框")
    doc.layers.add("粗实线")
    m = doc.modelspace()
    m.add_lwpolyline([(0, 0), (200, 0), (200, 100), (0, 100)], close=True,
                     dxfattribs={"layer": "图框"})
    m.add_line((10, 10), (190, 90), dxfattribs={"layer": "粗实线"})
    return doc


def codes(result):
    return {i["code"] for i in result["issues"]}


@pytest.mark.parametrize("text", ["蜗轮零件图", r"{\H1.25x;蜗轮零件图}", r"标题栏\P蜗轮零件图"])
def test_plain_and_formatted_part_titles_keep_the_same_dimension_gate(text):
    doc = sheet()
    doc.modelspace().add_text("减速器装配图")
    doc.modelspace().add_mtext(text)
    assert "MECHANICAL_SET_NO_DIMENSIONS" in codes(inspect_engineering_style(doc))


@pytest.mark.parametrize("bulge,constant", [(0, 0), (0.7, 0), (-1, None), (0.5, 1.5)])
def test_sheet_bounds_preserve_width_bulge_and_straight_sections(bulge, constant):
    from ezdxf import bbox
    from cad_skill_core.inspection.engineering_style import _sheet_bounds

    m = ezdxf.new("R2018").modelspace()
    line = m.add_line((2, 3), (8, 6))
    attrs = {} if constant is None else {"const_width": constant}
    poly = m.add_lwpolyline([(0, 1, 1, 0.2, bulge), (5, 10, 0, 0, 0), (12, 0, 0, 0, 0)],
                            format="xyseb", dxfattribs=attrs)
    actual = _sheet_bounds([(line, None), (poly, None)])
    expected = bbox.extents([line, poly], fast=True)
    assert actual.extmin.isclose(expected.extmin)
    assert actual.extmax.isclose(expected.extmax)


def fill(m, x=0, width=200, y=0, height=100):
    h = m.add_hatch(color=256)
    h.paths.add_polyline_path([(x, y), (x+width, y), (x+width, y+height), (x, y+height)], is_closed=True)
    return h


def test_tiled_white_background_and_fixed_rgb_are_rejected_without_mutation():
    doc = sheet()
    for x in range(4):
        fill(doc.modelspace(), x*50, 50).rgb = (255, 255, 255)
    report = inspect_engineering_style(doc)
    assert report["status"] == "failed"
    assert codes(report) >= {"SHEET_BACKGROUND", "TRUE_COLOR_OVERRIDE"}
    assert report["layouts"]["Model"]["solid_coverage"] > .97
    assert len(doc.modelspace()) == 6 and doc.modelspace()[-1].rgb == (255, 255, 255)
    assert json.loads(json.dumps(report, allow_nan=False)) == report


def test_solid_union_respects_holes_pattern_and_multiplicity():
    doc = sheet()
    m = doc.modelspace()
    ring = fill(m)
    ring.paths.add_polyline_path([(5, 5), (195, 5), (195, 95), (5, 95)], is_closed=True)
    fill(m).set_pattern_fill("ANSI31", color=256)
    for _ in range(12):
        fill(m, 70, 4)
    result = inspect_engineering_style(doc)
    assert result["status"] == "passed"
    assert 0.1 < result["layouts"]["Model"]["solid_coverage"] < .24


def _dimensioned_fill():
    doc = ezdxf.new("R2018", setup=True)
    space = doc.modelspace()
    path = [(0, 0), (20, 0), (20, 10), (0, 10)]
    outline = space.add_lwpolyline(path, close=True)
    face = fill(space, width=20, height=10)
    face.associate(face.paths[0], [outline])
    doc.layers.new("标注线")
    dim = space.add_linear_dim(base=(0, 24), p1=(0, 0), p2=(20, 0), dxfattribs={"layer": "标注线"})
    dim.render()
    return doc, outline, face, dim.dimension


def test_dimensioned_associative_section_extents_include_plotted_dimension_line():
    doc, outline, face, dim = _dimensioned_fill()
    report = inspect_engineering_style(doc)
    assert report["status"] == "passed", report
    assert .40 < report["layouts"]["Model"]["solid_coverage"] < .44
    assert report["layouts"]["Model"]["direct_geometry"] == 1
    assert face.dxf.handle in outline.get_reactors() and dim.dxf.text == "<>"


@pytest.mark.parametrize("case", ["inherited_layer", "rotated_start"])
def test_section_outline_and_dimension_layer_inheritance(case):
    doc, outline, face, dim = _dimensioned_fill()
    if case == "inherited_layer":
        doc.layers.new("剖面")
        outline.dxf.layer = face.dxf.layer = "剖面"
        doc.layers.get("0").off()
    else:
        vertices = face.paths[0].vertices
        vertices.append(vertices.pop(0))
    result = inspect_engineering_style(doc)
    assert result["status"] == "passed", result
    assert .40 < result["layouts"]["Model"]["solid_coverage"] < .44


@pytest.mark.parametrize("case", ["frame", "unlinked", "broken", "other_geometry", "detached", "hidden",
                                  "suppressed", "no_display_line", "no_plot", "additional_mask", "fake_position",
                                  "unrelated_line", "parallel_decoy", "stale_association", "locked",
                                  "overridden", "fake_label", "moved", "extrusion", "wrong_angle", "truncated"])
def test_sheet_mask_cannot_be_diluted_with_annotation_extents(case):
    doc, outline, face, dim = _dimensioned_fill()
    m = doc.modelspace()
    m.add_text("outside").set_placement((300, 300))
    m.add_point((600, 600))
    if case == "frame":
        doc.layers.new("图框")
        outline.dxf.layer = "图框"
    elif case == "unlinked":
        face.remove_association()
    elif case == "broken":
        outline.discard_reactor_handle(face.dxf.handle)
    elif case == "other_geometry":
        m.add_circle((5, 5), 2)
    elif case == "detached":
        dim.dxf.defpoint2 = (50, 50)
    elif case == "hidden":
        dim.dxf.invisible = 1
    elif case == "suppressed":
        dim.dxf.text = " "
    elif case == "no_display_line":
        for e in dim.get_geometry_block().query("LINE"):
            e.dxf.invisible = 1
    elif case == "no_plot":
        doc.layers.get("标注线").dxf.plot = 0
    elif case == "additional_mask":
        fill(m, width=20, height=10)
    elif case == "fake_position":
        dim.dxf.defpoint = (0, 500)
    elif case == "unrelated_line":
        # A displaced segment matching only the length is not a dimension
        # of this section even when its endpoints match a stale definition.
        block = dim.get_geometry_block()
        block.add_line((100, 300), (120, 300))
        dim.dxf.defpoint = (100, 300)
    elif case == "parallel_decoy":
        dim.get_geometry_block().add_line((0, 300), (20, 300))
        dim.dxf.defpoint = (0, 300)
    elif case == "moved":
        dim.dxf.insert = (0, -16, 0)
    elif case == "extrusion":
        dim.dxf.extrusion = (0, 1, 0)
    elif case == "wrong_angle":
        dim.dxf.angle = 90
    elif case == "truncated":
        for e in dim.get_geometry_block().query("LINE"):
            if e.dxf.start.y < 10:
                e.dxf.start = e.dxf.start.replace(y=12)
    elif case == "stale_association":
        face.paths[0].vertices[2] = (20, 9, 0)
    elif case == "locked":
        doc.layers.get("标注线").lock()
    elif case == "overridden":
        dim.dxf.text = "999"
    elif case == "fake_label":
        for e in dim.get_geometry_block().query("TEXT MTEXT"):
            e.dxf.invisible = 1
    report = inspect_engineering_style(doc)
    assert "SHEET_BACKGROUND" in codes(report), report
    if case == "stale_association":
        assert .94 < report["layouts"]["Model"]["solid_coverage"] < .96
    else:
        assert report["layouts"]["Model"]["solid_coverage"] == 1.0


def test_background_block_transform_and_paper_are_checked_separately():
    doc = sheet()
    tile = doc.blocks.new("tile")
    fill(tile, width=10, height=10)
    for space, width in ((doc.modelspace(), 1), (doc.layout(), 20)):
        space.add_line((0, 0), (200, 100))
        space.add_blockref("tile", (0, 0), dxfattribs={"xscale": width, "yscale": width/2})
    result = inspect_engineering_style(doc)
    assert result["layouts"]["Model"]["solid_coverage"] < 0.01
    assert result["layouts"]["Layout1"]["solid_coverage"] > .97
    assert "SHEET_BACKGROUND" in codes(result)


def test_single_sheet_in_nested_insert_is_not_an_editable_drawing():
    doc = ezdxf.new()
    inner = doc.blocks.new("a")
    for i in range(8):
        inner.add_circle((20*i, 10), 5)
    inner.add_text("Part", height=2)
    doc.blocks.new("b").add_blockref("a", (0, 0))
    doc.modelspace().add_blockref("b", (0, 0))
    doc.modelspace().add_point((0, 0))
    for mode in [None, "汇报展板"]:
        r = inspect_engineering_style(doc, presentation=mode)
        assert "SHEET_AS_BLOCK" in codes(r)
        assert r["layouts"]["Model"]["nested_geometry"] == 8


def test_symbols_and_unused_library_are_not_sheet_substitution():
    doc = sheet()
    sym = doc.blocks.new("阀门")
    sym.add_circle((0, 0), 1)
    sym.add_text("V")
    doc.modelspace().add_blockref("阀门", (10, 10))
    doc.modelspace().add_blockref("阀门", (50, 15))
    doc.blocks.new("unused").add_blockref("missing", (0, 0))
    assert inspect_engineering_style(doc)["status"] == "passed"


@pytest.mark.parametrize("shape", ["lines", "polyline", "classic", "spline"])
@pytest.mark.parametrize("single", [True, False])
def test_sheet_sized_geometry_only_block_measures_real_extents_and_shape(shape, single):
    doc = sheet()
    block = doc.blocks.new("geometry")
    points = [(4 * i, 0 if i % 2 == 0 else 70) for i in range(41)]
    if shape == "lines":
        for i in range(5):
            block.add_line((0, i * 16), (160, i * 16))
    elif shape == "polyline":
        block.add_lwpolyline(points)
    elif shape == "classic":
        block.add_polyline2d(points)
    else:
        block.add_open_spline(points)
    # Only an independent sheet number and a single loose line are outside.
    # Repeated/small component blocks should stay editable as library symbols.
    doc.modelspace().add_text("A-01", height=2)
    scale = 1.0 if single else .08
    doc.modelspace().add_blockref(block.name, (15, 15), dxfattribs={"xscale": scale, "yscale": scale})
    if not single:
        doc.modelspace().add_blockref(block.name, (125, 15), dxfattribs={"xscale": scale, "yscale": scale})
    assert ("SHEET_AS_BLOCK" in codes(inspect_engineering_style(doc))) == single


@pytest.mark.parametrize("mode", ["汇报展板", "景观效果图", "彩平图"])
def test_express_request_only_waives_graphic_styling(mode):
    doc = sheet()
    fill(doc.modelspace()).rgb = (32, 192, 217)
    doc.modelspace().add_text(mode)
    assert inspect_engineering_style(doc)["status"] == "failed"
    assert inspect_engineering_style(doc, presentation=mode)["status"] == "passed"
    image = doc.add_image_def("missing.png", (1500, 750))
    inner = doc.blocks.new("site")
    inner.add_image(image, (0, 0), (200, 100))
    doc.modelspace().add_blockref("site", (0, 0))
    r = inspect_engineering_style(doc, presentation=mode)
    assert "NON_EDITABLE_REFERENCE" in codes(r)
    assert r["entity_types"]["IMAGE"] == 1
    assert r["references"][0]["kind"] == "IMAGE"
    with pytest.raises(ValueError):
        inspect_engineering_style(doc, presentation="true")


def test_layer_rgb_and_entity_override_report():
    doc = sheet()
    doc.layers.get("粗实线").rgb = (0, 255, 0)
    doc.modelspace()[1].dxf.color = 4
    r = inspect_engineering_style(doc, generated=True)
    assert {"TRUE_COLOR_OVERRIDE", "NOT_BYLAYER"} <= codes(r)
    assert r["color_overrides"] == 1


def test_site_layers_do_not_mix_text_and_geometry():
    doc = sheet()
    doc.layers.add("道路")
    doc.modelspace().add_line((10, 2), (100, 2), dxfattribs={"layer": "道路"})
    label = doc.modelspace().add_text("一号路", dxfattribs={"layer": "道路"})
    assert "SITE_LAYER_MIX" in codes(inspect_engineering_style(doc))
    doc.layers.add("文字")
    label.dxf.layer = "文字"
    assert inspect_engineering_style(doc)["status"] == "passed"


@pytest.mark.parametrize("objects", ["geometry text", "geometry dimension", "text dimension", "geometry text dimension"])
def test_site_mixed_custom_layer_is_detected_even_before_site_geometry(objects):
    doc = sheet()
    doc.layers.add("BUILDINGS")
    doc.layers.add("Site-Mix")
    space = doc.modelspace()
    if "geometry" in objects:
        space.add_lwpolyline([(10, 30), (80, 30), (100, 23)], dxfattribs={"layer": "Site-Mix"})
    if "text" in objects:
        space.add_mtext("道路名称", dxfattribs={"layer": "SITE-MIX"})
    if "dimension" in objects:
        dim = space.add_linear_dim(base=(0, 20), p1=(0, 0), p2=(10, 0))
        dim.render()
        dim.dimension.dxf.layer = "site-mix"
    assert not inspect_engineering_style(doc)["site_plan"]
    space.add_circle((20, 20), 3, dxfattribs={"layer": "BUILDINGS"})
    for mode in (None, "彩平图"):
        assert "SITE_LAYER_MIX" in codes(inspect_engineering_style(doc, presentation=mode))


def test_site_custom_layers_allow_separate_annotations_symbols_and_frames():
    from cad_skill_core.geometry.dxf_writer import mark_titleblock_item

    doc = sheet()
    space = doc.modelspace()
    for name in ("道路-主路", "PLANTING", "专业文字", "专业尺寸", "支路轮廓"):
        doc.layers.add(name)
    space.add_line((10, 20), (100, 20), dxfattribs={"layer": "道路-主路"})
    space.add_line((15, 30), (100, 30), dxfattribs={"layer": "支路轮廓"})
    space.add_text("未打印", dxfattribs={"layer": "支路轮廓", "invisible": 1})
    space.add_text("道路名称", dxfattribs={"layer": "专业文字"})
    space.add_leader([(20, 10), (30, 10)], dxfattribs={"layer": "专业文字"})
    dim = space.add_linear_dim(base=(0, 20), p1=(0, 0), p2=(10, 0))
    dim.render()
    dim.dimension.dxf.layer = "专业尺寸"
    space.add_text("设计单位", dxfattribs={"layer": "图框"})
    mark_titleblock_item(space.add_text("审核", dxfattribs={"layer": "粗实线"}))
    symbol = doc.blocks.new("树号")
    symbol.add_circle((0, 0), 3)
    symbol.add_text("A")
    space.add_blockref(symbol.name, (30, 40), dxfattribs={"layer": "PLANTING"})
    report = inspect_engineering_style(doc)
    assert report["site_plan"] and report["status"] == "passed", report


@pytest.mark.parametrize("case", [
    "constant", "hidden", "not_constant", "unused", "hidden_parent", "nonplot", "transparent", "overridden",
])
def test_mixed_sheet_title_uses_only_placed_printable_constant_attdefs(case):
    doc = sheet()
    doc.modelspace().add_text("减速器装配图")
    inner = doc.blocks.new("title_cell")
    title = inner.add_attdef("PART", (0, 0), text="蜗轮零件图", dxfattribs={"flags": 2})
    outer = doc.blocks.new("TITLEBLOCK")
    insert = outer.add_blockref(inner.name, (0, 0))
    if case == "hidden":
        title.dxf.flags = 3
    elif case == "not_constant":
        title.dxf.flags = 0
    elif case == "transparent":
        title.transparency = 1
    elif case == "overridden":
        insert.add_attrib("PART", "总图明细", (0, 0))
    if case != "unused":
        ref = doc.layout().add_blockref(outer.name, (0, 0))
        if case == "hidden_parent":
            ref.dxf.invisible = 1
        elif case == "nonplot":
            doc.layers.add("draft").dxf.plot = 0
            ref.dxf.layer = "draft"
    result = codes(inspect_engineering_style(doc))
    assert "STYLE_INSPECTION_INCOMPLETE" not in result
    assert ("MECHANICAL_SET_NO_DIMENSIONS" in result) == (case == "constant")


def test_cyclic_insert_fails_closed():
    doc = sheet()
    doc.blocks.new("ring").add_blockref("ring", (0, 0))
    doc.modelspace().add_blockref("ring", (0, 0))
    assert "UNRESOLVED_INSERT" in codes(inspect_engineering_style(doc))


def test_writer_creates_separate_chinese_site_layers_without_mutating_input(tmp_path):
    from cad_skill_core.geometry.entities import LineEntity
    from cad_skill_core.geometry.dxf_writer import write_dxf
    from cad_skill_core.schema.io import load_spec
    from cad_skill_core.standards.profile import load_standard
    from tests.helpers import RUNTIME_ROOT

    standard = load_standard("gb-mechanical")
    spec = load_spec(RUNTIME_ROOT / "tests/fixtures/specs/simple-flange.json")
    spec.geometry.entities = [
        LineEntity(kind="line", layer=name, start=(float(i), 0.), end=(float(i), 4.),
                   source_id=spec.geometry.entities[0].source_id)
        for i, name in enumerate(["BUILDING", "ROAD", "绿化"])]
    prior = spec.model_dump_json()
    path = tmp_path/"site.dxf"
    write_dxf(spec, standard, {}, path)
    doc = ezdxf.readfile(path)
    assert [e.dxf.layer for e in doc.modelspace()] == ["建筑", "道路", "绿化"]
    assert all(name in doc.layers for name in ["建筑", "道路", "绿化", "文字", "标注线"])
    assert all(e.dxf.color == 256 and e.rgb is None for e in doc.modelspace())
    assert inspect_engineering_style(doc, generated=True)["status"] == "passed"
    assert "建筑" not in standard.layers and spec.model_dump_json() == prior


def test_solid_fill_cannot_use_a_repeated_block_to_hide_coverage():
    doc = sheet()
    p = doc.blocks.new("tiny")
    p.add_solid([(0, 0), (5, 0), (0, 5), (5, 5)])
    doc.modelspace().add_blockref("tiny", (0, 0), dxfattribs={
        "row_count": 20, "row_spacing": 5, "column_count": 40, "column_spacing": 5})
    assert "SHEET_BACKGROUND" in codes(inspect_engineering_style(doc))


@pytest.mark.parametrize("kind", ["solid_name", "border_stroke", "lone_stroke", "dim_solid", "dim_stroke"])
def test_actual_plot_coverage_including_display_blocks_and_frames(kind):
    doc = ezdxf.new() if kind == "lone_stroke" else sheet()
    space = doc.modelspace()
    if kind.startswith("dim"):
        dim = space.add_linear_dim(base=(10, 5), p1=(0, 0), p2=(20, 0))
        dim.render()
        assert inspect_engineering_style(doc)["status"] == "passed"
        space = dim.dimension.get_geometry_block()
    if kind == "solid_name":
        h = fill(space)
        h.dxf.solid_fill = 0
        assert h.dxf.pattern_name == "SOLID"
    elif kind.endswith("_stroke"):
        space.add_lwpolyline([(0, 50), (200, 50)], dxfattribs={
            "const_width": 100, "layer": "图框" if kind == "border_stroke" else "0",
        })
    else:
        space.add_solid([(0, 0), (200, 0), (0, 100), (200, 100)])
    report = inspect_engineering_style(doc)
    assert "SHEET_BACKGROUND" in codes(report), report


def test_unframed_thin_stroke_alone_is_not_a_sheet():
    doc = ezdxf.new()
    doc.modelspace().add_lwpolyline([(0, 50), (200, 50)], dxfattribs={"const_width": 0.35})
    assert inspect_engineering_style(doc)["status"] == "passed"


def test_unused_and_nonplot_layers_do_not_activate_site_or_print_colors():
    doc = sheet()
    doc.layers.add("ROAD")
    doc.layers.add("建筑").off()
    doc.modelspace().add_text("轴")
    doc.modelspace().add_circle((1, 2), 1, dxfattribs={"layer": "建筑"}).rgb = (0, 0, 255)
    report = inspect_engineering_style(doc)
    assert report["status"] == "passed" and not report["site_plan"]
    assert report["rgb_objects"] == 1
    assert any(x["code"] == "TRUE_COLOR_OVERRIDE" for x in report["warnings"])
    image = doc.add_image_def("missing.png", (300, 200))
    doc.modelspace().add_image(image, (0, 0), (200, 100), dxfattribs={"layer": "建筑"})
    assert "NON_EDITABLE_REFERENCE" in codes(inspect_engineering_style(doc))


@pytest.mark.parametrize("array", [False, True])
def test_small_complex_symbol_and_repeated_instances_are_not_whole_sheets(array):
    doc = ezdxf.new() if array else sheet()
    sym = doc.blocks.new("standard-valve")
    for i in range(40):
        sym.add_circle((0, 0), 2 + i/100)
    sym.add_text("V")
    cols = {"column_count": 3, "column_spacing": 60} if array else {}
    doc.modelspace().add_blockref(sym.name, (20, 20), dxfattribs=cols)
    report = inspect_engineering_style(doc)
    assert report["status"] == "passed", report


def test_actual_drawing_sized_block_in_frame_still_fails():
    doc = sheet()
    sym = doc.blocks.new("part")
    for i in range(40):
        sym.add_circle((20 + i*4, 50), 40)
    sym.add_text("V")
    doc.modelspace().add_blockref(sym.name, (0, 0))
    assert "SHEET_AS_BLOCK" in codes(inspect_engineering_style(doc))
