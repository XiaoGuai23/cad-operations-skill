"""Read real PDF paint operations from the independent Matplotlib replot."""
import ezdxf
import pytest
from pypdf import PdfReader

from cad_skill_core.cad_drivers import vector_pdf_delivery as plots


def _strokes(pdf):
    width, pattern = 1.0, ()
    stack, strokes = [], []
    for args, op in PdfReader(pdf).pages[0].get_contents().operations:
        if op == b"q":
            stack.append((width, pattern))
        elif op == b"Q":
            width, pattern = stack.pop()
        elif op == b"w":
            width = float(args[0])
        elif op == b"d":
            pattern = tuple(float(v) for v in args[0])
        elif op in {b"S", b"s", b"B", b"b", b"B*", b"b*"}:
            strokes.append((round(width * 25.4 / 72, 3), len(pattern)))
    return strokes


def _replot(tmp_path, doc, layout):
    src = tmp_path / "plot.dxf"
    output = tmp_path / "independent.pdf"
    doc.saveas(src)
    before = src.read_bytes()
    result = plots._export_dxf_matplotlib_pdf(src, output, layout_names=[layout.name])
    assert result and result["backend"] == "ezdxf_matplotlib_pdf"
    assert src.read_bytes() == before
    return _strokes(output)


@pytest.mark.parametrize("layout_name", ["Model", "with_block", "paper"])
def test_independent_pdf_uses_physical_layer_weights_and_entity_overrides(tmp_path, layout_name):
    pytest.importorskip("matplotlib")
    doc = ezdxf.new("R2018")
    doc.units = ezdxf.units.MM
    doc.layers.add("轮廓", lineweight=70)
    doc.layers.add("细线", lineweight=18)
    doc.layers.add("不打印", lineweight=90, plot=False)
    assert not doc.layers.get("不打印").dxf.plot
    layout = doc.modelspace()
    if layout_name == "paper":
        layout = doc.layouts.new("底板")
        layout.page_setup(size=(297, 210), margins=(0, 0, 0, 0), units="mm")
    elif layout_name == "with_block":
        # INSERT requires the general ezdxf frontend even in Model.
        block = doc.blocks.new("details")
        block.add_line((0, 0), (10, 0), dxfattribs={"layer": "细线"})
        layout.add_blockref("details", (80, 50))
    for y, layer, lw in [(10, "轮廓", -1), (20, "细线", -1), (30, "轮廓", 35), (40, "不打印", -1)]:
        layout.add_line((10, y), (100, y), dxfattribs={"layer": layer, "lineweight": lw})
    strokes = _replot(tmp_path, doc, layout)
    assert {width for width, _ in strokes} == {0.18, 0.35, 0.7}


def test_dashed_dashdot_and_continuous_are_distinct_in_model_pdf(tmp_path):
    pytest.importorskip("matplotlib")
    doc = ezdxf.new("R2018", setup=True)
    doc.units = ezdxf.units.M
    doc.layers.add("Axis", linetype="DASHDOT", lineweight=25)
    layout = doc.modelspace()
    for y, name, width in [(0.02, "BYLAYER", -1), (0.04, "DASHED", 18),
                            (0.06, "CONTINUOUS", 50), (0.08, "DASHDOT", 35)]:
        layout.add_line((0.01, y), (0.1, y), dxfattribs={"layer": "Axis", "linetype": name, "lineweight": width})
    assert set(_replot(tmp_path, doc, layout)) == {(0.25, 4), (0.18, 2), (0.5, 0), (0.35, 4)}


def test_thin_hatch_hairline_and_default_weights_do_not_collapse(tmp_path):
    pytest.importorskip("matplotlib")
    doc = ezdxf.new("R2018")
    doc.units = ezdxf.units.MM
    doc.layers.add("剖面", lineweight=13)
    model = doc.modelspace()
    model.add_line((0, 0), (80, 0), dxfattribs={"lineweight": 0})
    model.add_circle((25, 27), 7, dxfattribs={"lineweight": -3})
    model.add_lwpolyline([(0, 1), (80, 1), (80, 50), (0, 50)], close=True, dxfattribs={"lineweight": 50})
    hatch = model.add_hatch(dxfattribs={"layer": "剖面"})
    hatch.set_pattern_fill("ANSI31", scale=1.0)
    hatch.paths.add_polyline_path([(40, 10), (70, 10), (70, 40), (40, 40)], is_closed=True)
    assert {w for w, _ in _replot(tmp_path, doc, model)} == {0.018, 0.13, 0.25, 0.5}
