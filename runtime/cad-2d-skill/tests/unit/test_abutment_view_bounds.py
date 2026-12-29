"""A wider deck must not move the side-view wall dimension out of its scale region."""
import pytest

from cad_skill_core.civil import bridge_drawings as bridge
from cad_skill_core.revision.post_verify import resolve_effective_dimlfac


@pytest.mark.parametrize(("width", "expected"), [(12, 50), (38, 75), (60, 75)])
def test_backwall_and_witness_line_fit_registered_a3_view(width, expected):
    calc = bridge.run_full_bridge_calculation(dict(
        preset="custom", num_spans=2, standard_span_m=30., deck_width_m=width, pier_height_m=10.,
    ))
    doc = bridge._draw_rebar_detail(dict(preset="custom", _calc_report=calc, component="abutment_rebar"))
    bridge._bind_bridge_dimension_scales(doc)
    views, _ = bridge.extract_dxf_views_and_meta(doc)
    side, = [v for v in views if v["paper_bounds"][0] == 340]
    left, bottom, right, top = side["paper_bounds"]
    assert side["scale_denom"] == expected
    assert right <= 408 and top <= 284
    dims = []
    for dim in doc.modelspace().query("DIMENSION"):
        middle = dim.dxf.defpoint2.lerp(dim.dxf.defpoint3)
        if left <= middle.x <= right and bottom <= middle.y <= top:
            dims.append(dim)
    wall, = [dim for dim in dims if dim.dxf.text == "1750"]
    assert resolve_effective_dimlfac(doc, wall) == expected
    assert wall.get_measurement() * expected == pytest.approx(1750)
    for pt in (wall.dxf.defpoint, wall.dxf.defpoint2, wall.dxf.defpoint3):
        assert left <= pt.x <= right and bottom <= pt.y <= top
