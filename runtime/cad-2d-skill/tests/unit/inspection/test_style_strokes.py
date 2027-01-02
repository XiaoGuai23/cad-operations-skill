"""Boundary checks for planar linework, layer inheritance and section detection."""
import ezdxf
import pytest
from ezdxf import bbox

from cad_skill_core.inspection.engineering_style import _sheet_bounds, inspect_engineering_style
from cad_skill_core.inspection.gear_contours import _has_centre_style


@pytest.mark.parametrize("constant", [None, 0.0, 0.5])
@pytest.mark.parametrize("width,bulge", [(0, 0), (0, 0.9), (0.8, 0), (0.3, -1.4)])
def test_strokes_inside_and_outside_the_sheet_preserve_bounds_and_fill_count(constant, width, bulge):
    doc = ezdxf.new("R2018")
    m = doc.modelspace()
    line = m.add_line((-20, -10), (120, 80))
    attrs = {} if constant is None else dict(const_width=constant)
    paths = [m.add_lwpolyline([(0, i, 0, width, bulge), (10, i+4, width, 0, 0), (14, i+2, 0, 0, 0)],
                              format="xyseb", dxfattribs=attrs)
             for i in (3, 8, 40, 85)]
    actual = _sheet_bounds([(e, None) for e in (line, *paths)])
    expected = bbox.extents([line, *paths], fast=True)
    assert actual.extmin.isclose(expected.extmin)
    assert actual.extmax.isclose(expected.extmax)
    result = inspect_engineering_style(doc)
    assert result["layouts"]["Model"]["solid_fills"] == sum(e.has_width for e in paths)
    # A wide polyline is editable geometry as well as an area to measure.
    assert result["layouts"]["Model"]["direct_geometry"] == 1 + len(paths)


def test_a_width_added_after_inspection_and_layer_overrides_are_not_cached():
    doc = ezdxf.new("R2018")
    m = doc.modelspace()
    m.add_line((0, 0), (200, 100))
    poly = m.add_lwpolyline([(0, 50), (200, 50)])
    assert inspect_engineering_style(doc)["status"] == "passed"
    poly[0] = (0, 50, 100, 100, 0)
    def codes():
        return {i["code"] for i in inspect_engineering_style(doc, generated=True)["issues"]}
    assert "SHEET_BACKGROUND" in codes()
    poly.dxf.const_width = 0
    poly.rgb = (230, 90, 50)
    assert "SHEET_BACKGROUND" not in codes() and "TRUE_COLOR_OVERRIDE" in codes()
    del poly.rgb
    assert not codes()


@pytest.mark.parametrize("index", range(5))
def test_nonfinite_vertex_cannot_disappear_inside_valid_sheet_bounds(index):
    m = ezdxf.new("R2018").modelspace()
    line = m.add_line((0, 0), (100, 100))
    poly = m.add_lwpolyline([(4, 4), (5, 9), (12, 3)])
    poly.lwpoints.values[1, index] = float("nan")
    with pytest.raises(ValueError, match="non-finite"):
        _sheet_bounds([(line, None), (poly, None)])


def test_gear_precheck_honours_explicit_and_layer_linetypes_and_inserts():
    doc = ezdxf.new("R2018")
    m = doc.modelspace()
    a = m.add_line((0, 0), (5, 5))
    b = m.add_line((1, 0), (6, 5))
    assert not _has_centre_style(doc, m)
    a.dxf.linetype = "DaShDoT"
    assert not _has_centre_style(doc, m)
    b.dxf.linetype = "center2"
    assert _has_centre_style(doc, m)
    b.dxf.discard("linetype")
    doc.layers.add("中心线")
    b.dxf.layer = "中心线"
    assert _has_centre_style(doc, m)
    b.dxf.layer = "0"
    a.dxf.discard("linetype")
    assert not _has_centre_style(doc, m)
    p = m.add_lwpolyline([(2, 3), (4, 5)], dxfattribs={"linetype": "ACAD_ISO04W100"})
    assert _has_centre_style(doc, m)
    p.dxf.discard("linetype")
    assert not _has_centre_style(doc, m)
    doc.blocks.new("details")
    m.add_blockref("details", (2, 0))
    assert _has_centre_style(doc, m)
