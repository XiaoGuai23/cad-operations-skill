"""Use the same exact planar arc extrema during layout and DXF readback."""

from math import sqrt

import ezdxf
from ezdxf import bbox
import pytest

from cad_skill_core.inspection.checks import _entity_bounds
from cad_skill_core.layout.annotations import _fast_simple_entities_extents


def test_projected_ball_end_keeps_its_exact_width_on_readback(tmp_path):
    doc = ezdxf.new()
    model = doc.modelspace()
    model.add_arc((104, 55.5), 18, 131.81031623198632, 48.18968376801365)
    model.add_lwpolyline([(92, 66), (92, 168), (104, 168)])
    model.add_line((104, 168), (104, 168.5))
    expected = (86, 37.5, 122, 168.5)
    assert _fast_simple_entities_extents(list(model)) == pytest.approx(expected, abs=1e-10)
    path = tmp_path / "ball-end.dxf"
    doc.saveas(path)
    reopened = ezdxf.readfile(path).modelspace()
    arc, = reopened.query("ARC")
    high_y = max(arc.start_point.y, arc.end_point.y)
    assert _entity_bounds(arc) == pytest.approx((86, 37.5, 122, high_y), abs=1e-10)
    assert _fast_simple_entities_extents(list(reopened)) == pytest.approx(expected, abs=1e-10)


@pytest.mark.parametrize(("start", "end", "expected"), [
    (-60, 60, (1, -sqrt(3), 2, sqrt(3))),
    (30, 60, (1, 1, sqrt(3), sqrt(3))),
    (0, 360, (-2, -2, 2, 2)),
])
def test_native_arc_respects_wrapping_and_partial_quadrants(start, end, expected):
    arc = ezdxf.new().modelspace().add_arc((0, 0), 2, start, end)
    assert _fast_simple_entities_extents([arc]) == pytest.approx(expected, abs=1e-10)
    assert _entity_bounds(arc) == pytest.approx(expected, abs=1e-10)


@pytest.mark.parametrize("attrs", [
    {"extrusion": (0, 0, -1)},
    {"extrusion": (0, 0.5, 1)},
    {"extrusion": (1e-8, 0, 1)},
    {"thickness": 1.5},
])
def test_nonstandard_arc_keeps_general_dxf_measurement(attrs):
    arc = ezdxf.new().modelspace().add_arc((10, 7), 18, 132, 48, dxfattribs=attrs)
    assert _fast_simple_entities_extents([arc]) is None
    extents = bbox.extents([arc])
    assert _entity_bounds(arc) == pytest.approx((
        extents.extmin.x, extents.extmin.y, extents.extmax.x, extents.extmax.y,
    ), abs=1e-10)
