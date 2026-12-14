"""Regression cases for equal counts and bounding boxes with changed drawing content."""

from pathlib import Path

import ezdxf
import pytest

from cad_skill_core.cad_drivers.roundtrip import verify_dxf_structural_equivalence


@pytest.mark.parametrize("kind", [
    "TEXT", "MTEXT", "ATTDEF", "ATTRIB", "dimension", "dimension_block", "block", "paper", "standard",
])
def test_referenced_style_same_name_changed_font_is_not_equivalent(tmp_path, kind):
    doc = ezdxf.new("R2010", setup=True)
    style = "Standard" if kind == "standard" else "项目文字"
    if style not in doc.styles:
        doc.styles.add(style, font="simsun.ttc")
    doc.styles.get(style).dxf.font = "simsun.ttc"
    msp = doc.modelspace()
    msp.add_line((-100, -100), (100, 100))
    attrs = {"style": style}
    if kind in ("TEXT", "standard"):
        msp.add_text("厚 4cm", dxfattribs=attrs)
    elif kind == "MTEXT":
        msp.add_mtext("中文注记", dxfattribs=attrs)
    elif kind == "paper":
        doc.layout().add_text("图号", dxfattribs=attrs)
    elif kind in ("dimension", "dimension_block"):
        dim = msp.add_linear_dim(base=(0, 10), p1=(0, 0), p2=(20, 0))
        dim.render()
        if kind == "dimension":
            dim.dimension.get_dim_style().dxf.dimtxsty = style
        else:
            dim.dimension.get_geometry_block().query("MTEXT").first.dxf.style = style
    else:
        block = doc.blocks.new("TAG_BLOCK")
        if kind == "ATTDEF":
            block.add_attdef("ID", insert=(1, 2), text="甲", dxfattribs=attrs)
        elif kind == "block":
            block.add_text("图号", dxfattribs=attrs)
        ref = msp.add_blockref("TAG_BLOCK", (0, 0))
        if kind == "ATTRIB":
            ref.add_attrib("ID", "乙", (0, 0), dxfattribs=attrs)
    a, b = tmp_path / "original.dxf", tmp_path / "changed.dxf"
    doc.saveas(a)
    doc.styles.get(style).dxf.font = "ARIALUNI.ttf"
    doc.saveas(b)
    result = verify_dxf_structural_equivalence(a, b, compare_edit_geometry=True)
    issue, = [i for i in result.issues if i.code == "ROUNDTRIP_TEXT_STYLE_CHANGED"]
    assert result.status == "failed" and issue.severity == "error"
    assert issue.details == {"style": style.casefold(), "fields": ["font"]}
    # A strict result cached by file hash must not silently change the legacy check.
    assert verify_dxf_structural_equivalence(a, b, compare_edit_geometry=False).status == "passed"


@pytest.mark.parametrize(("field", "value"), [
    ("bigfont", "hztxt.shx"), ("width", 0.85), ("height", 4.0),
    ("oblique", 15.0), ("generation_flags", 2), ("font", "SImSUn.TTC"), ("unused", "STSong.ttf"),
])
def test_referenced_style_effective_properties(tmp_path, field, value):
    a, b = tmp_path / "original.dxf", tmp_path / "copy.dxf"
    doc = ezdxf.new()
    doc.styles.add("Used", font="simsun.ttc")
    doc.styles.add("Unused", font="unused.ttf")
    doc.modelspace().add_text("图号", dxfattribs={"style": "used"})
    doc.saveas(a)
    if field == "unused":
        doc.styles.get("Unused").dxf.font = value
    else:
        doc.styles.get("Used").dxf.set(field, value)
    doc.saveas(b)
    result = verify_dxf_structural_equivalence(a, b, compare_edit_geometry=True)
    if field in ("unused", "font"):
        assert result.status == "passed"
    else:
        issue, = [i for i in result.issues if i.code == "ROUNDTRIP_TEXT_STYLE_CHANGED"]
        assert issue.details == {"style": "used", "fields": [field]}
        assert result.status == "failed"


def _fixture(tmp_path: Path):
    src = tmp_path / "source.dxf"
    doc = ezdxf.new("R2010", setup=True)
    doc.units = ezdxf.units.MM
    doc.layers.add("零件", color=7)
    m = doc.modelspace()
    m.add_line((-5, -5), (110, 75))
    m.add_line((0, 0), (100, 0), dxfattribs={"layer": "零件"})
    m.add_text("直径 ⌀10", height=3.5, dxfattribs={"layer": "零件", "insert": (3, 26)})
    doc.dimstyles.add("校准", dxfattribs={"dimlfac": 0.1, "dimrnd": 1e-6, "dimdec": 6})
    dim = m.add_linear_dim(base=(50, 10), p1=(0, 0), p2=(100, 0), text="<>cm", dimstyle="校准")
    dim.render()
    boundary = m.add_lwpolyline([(20, 20), (60, 20), (60, 40), (20, 40)], close=True)
    hatch = m.add_hatch()
    hatch.set_pattern_fill("ANSI31", scale=1.5)
    path = hatch.paths.add_polyline_path(boundary.get_points("xy"), is_closed=True)
    hatch.associate(path, [boundary])
    hatch2 = m.add_hatch()
    edge = hatch2.paths.add_edge_path()
    edge.add_arc((75, 30), radius=5, start_angle=0, end_angle=360)
    doc.saveas(src)
    return src, ezdxf.readfile(src)


def _compare(src, doc, tmp_path):
    dest = tmp_path / "converted.dxf"
    doc.saveas(dest)
    return verify_dxf_structural_equivalence(src, dest, compare_edit_geometry=True)


@pytest.mark.parametrize("changed", [
    "factor", "override", "precision", "rounding", "suffix", "cached_text", "decimal_separator",
    "line_color", "line_rgb", "linetype", "text_style", "layer_rgb", "layer_color", "layer_linetype",
    "boundary_vertex", "arc_radius", "hatch_angle", "hatch_scale", "unlinked", "missing_reactor",
])
def test_unchanged_extents_do_not_hide_native_edit_drift(tmp_path: Path, changed: str):
    src, doc = _fixture(tmp_path)
    m = doc.modelspace()
    dim = m.query("DIMENSION").first
    style = dim.get_dim_style()
    line = m.query('LINE[layer=="零件"]').first
    layer = doc.layers.get("零件")
    fill, arc_fill = m.query("HATCH")
    if changed == "factor":
        style.dxf.dimlfac *= 10
    elif changed == "override":
        dim.set_acad_dstyle({"dimlfac": 5})
    elif changed == "precision":
        style.dxf.dimdec = 0
    elif changed == "rounding":
        style.dxf.dimrnd = 2
    elif changed == "suffix":
        dim.set_acad_dstyle({"dimpost": "<>mm"})
    elif changed == "decimal_separator":
        style.dxf.dimdsep = ord(";")
    elif changed == "cached_text":
        dim.get_geometry_block().query("MTEXT").first.text = "999cm"
    elif changed == "line_color":
        line.dxf.color = 6
    elif changed == "line_rgb":
        line.rgb = (110, 120, 130)
    elif changed == "linetype":
        line.dxf.linetype = "DASHED"
    elif changed == "text_style":
        doc.styles.add("Copied", font="simsun.ttc")
        m.query("TEXT").first.dxf.style = "Copied"
    elif changed == "layer_rgb":
        layer.rgb = (10, 20, 30)
    elif changed == "layer_color":
        layer.color = 6
    elif changed == "layer_linetype":
        layer.dxf.linetype = "DASHED"
    elif changed == "boundary_vertex":
        fill.paths[0].vertices[1] = (58, 20, 0.0)
    elif changed == "arc_radius":
        arc_fill.paths[0].edges[0].radius = 6
    elif changed == "hatch_angle":
        fill.dxf.pattern_angle = 40.0
    elif changed == "hatch_scale":
        fill.dxf.pattern_scale = 0.5
    elif changed == "unlinked":
        fill.remove_association()
    elif changed == "missing_reactor":
        m.query("LWPOLYLINE").first.discard_reactor_handle(fill.dxf.handle)
    report = _compare(src, doc, tmp_path)
    assert report.status == "failed"
    assert any(i.severity == "error" and i.code in {
        "ROUNDTRIP_EDIT_GEOMETRY_CHANGED", "ROUNDTRIP_LAYER_STATE_CHANGED", "ROUNDTRIP_LAYER_STYLE_DRIFT",
    } for i in report.issues)


def test_equivalent_styles_and_cyclic_hatch_vertices_survive(tmp_path: Path):
    src, doc = _fixture(tmp_path)
    m = doc.modelspace()
    dim = m.query("DIMENSION").first
    copied = doc.dimstyles.duplicate_entry(dim.dxf.dimstyle, "校准副本")
    dim.dxf.dimstyle = copied.dxf.name
    path = m.query("HATCH").first.paths[0]
    path.vertices[:] = path.vertices[1:] + path.vertices[:1]
    line = m.query('LINE[layer=="零件"]').first
    line.dxf.color = 256
    line.dxf.linetype = "ByLayer"
    report = _compare(src, doc, tmp_path)
    assert report.status == "passed", report.issues
