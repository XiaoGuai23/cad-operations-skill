"""Mixed mechanical sheets must not pass with text-only dimensions."""
import ezdxf
import pytest

from cad_skill_core.inspection.engineering_style import inspect_engineering_style


def check(doc):
    return "MECHANICAL_SET_NO_DIMENSIONS" in {i["code"] for i in inspect_engineering_style(doc)["issues"]}


def drawing():
    doc = ezdxf.new()
    m = doc.modelspace()
    m.add_text("蜗轮蜗杆减速器装配图")
    m.add_text("Φ90 H7", dxfattribs={"layer": "DIM"})
    m.add_circle((0, 0), 3)
    m.add_line((0, 0), (1, 3))
    return doc


def test_plain_assembly_and_detail_titles():
    doc = drawing()
    assert not check(doc)
    doc.modelspace().add_text("蜗轮零件图  EX-16")
    doc.modelspace().add_text("蜗杆轴零件工作图  EX-07")
    assert check(doc)


@pytest.mark.parametrize("visibility", ["off", "nonplot", "frozen", "locked", "invisible", "visible"])
def test_only_visible_editable_dimensions_count(visibility):
    doc = drawing()
    m = doc.modelspace()
    m.add_mtext(r"{\H1.2x;蜗杆轴零件工作图}  EX-07")
    layer = doc.layers.add("D")
    if visibility == "off":
        layer.off()
    elif visibility == "nonplot":
        layer.dxf.plot = 0
    elif visibility == "frozen":
        layer.freeze()
    elif visibility == "locked":
        layer.lock()
    dim = m.add_linear_dim(base=(0, 5), p1=(0, 0), p2=(10, 0))
    dim.render()
    dim.dimension.dxf.layer = "D"
    dim.dimension.dxf.invisible = int(visibility == "invisible")
    assert check(doc) == (visibility != "visible")


def test_title_block_and_hidden_insert():
    doc = drawing()
    block = doc.blocks.new("TITLE_BOX")
    block.add_text("蜗轮零件图")
    ref = doc.modelspace().add_blockref(block.name, (0, 0))
    ref.dxf.invisible = 1
    assert not check(doc)
    ref.dxf.invisible = 0
    assert check(doc)


def test_attribute_and_paper_layout():
    doc = drawing()
    block = doc.blocks.new("TB")
    block.add_attdef("TITLE", (0, 0))
    ref = doc.layout().add_blockref(block.name, (0, 0))
    title = ref.add_attrib("TITLE", "蜗轮零件图", (0, 0))
    title.dxf.flags = 1
    assert not check(doc)
    title.dxf.flags = 0
    assert check(doc)


@pytest.mark.parametrize("note", ["请按零件图要求加工", "详见蜗轮零件图 EX-07", "其余尺寸请参见零件图", "Refer to part drawing EX-1"])
def test_notes_are_not_titles(note):
    doc = drawing()
    doc.modelspace().add_text(note)
    assert not check(doc)


def test_mixed_titles_in_single_mtext():
    doc = ezdxf.new()
    doc.modelspace().add_mtext(r"蜗轮蜗杆装配图\P蜗杆轴零件图")
    assert check(doc)


@pytest.mark.parametrize("case", ["no_display", "hidden_label", "suppressed", "transparent", "transparent_layer"])
def test_incomplete_or_unprinted_dimension_cannot_stand_in_for_a_visible_label(case):
    doc = drawing()
    m = doc.modelspace()
    m.add_text("壳体零件图")
    dim = m.add_linear_dim(base=(0, 5), p1=(0, 0), p2=(10, 0))
    if case != "no_display":
        dim.render()
    d = dim.dimension
    if case == "hidden_label":
        for item in d.get_geometry_block().query("TEXT MTEXT"):
            item.dxf.invisible = 1
    elif case == "suppressed":
        d.dxf.text = " "
    elif case == "transparent":
        d.transparency = 1
    elif case == "transparent_layer":
        doc.layers.add("NONPRINT").transparency = 1
        d.dxf.layer = "NONPRINT"
    assert check(doc)


def test_hidden_title_is_not_a_second_sheet():
    doc = drawing()
    doc.modelspace().add_text("蜗轮零件图").transparency = 1
    assert not check(doc)
