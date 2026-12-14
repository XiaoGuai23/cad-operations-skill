"""Plotted sheet coordinates must survive an otherwise equivalent DXF readback."""
from pathlib import Path

import ezdxf
import pytest

from cad_skill_core.cad_drivers.roundtrip import verify_dxf_structural_equivalence


def _drawing(tmp_path: Path, *, window=False):
    doc = ezdxf.new("R2018")
    doc.units = ezdxf.units.MM
    doc.modelspace().add_line((0, 0), (100, 20))
    page = doc.layouts.new("样图")
    page.page_setup(size=(297, 210), margins=(0, 0, 0, 0), units="mm")
    page.add_viewport(center=(142, 96), size=(204, 126), view_center_point=(50, 10), view_height=126)
    if window:
        page.dxf.plot_type = 4
        page.dxf.plot_window_x2 = 100
        page.dxf.plot_window_y2 = 75
    src = tmp_path / "before.dxf"
    doc.saveas(src)
    after = ezdxf.readfile(src)
    layout = after.layouts.get("样图")
    return src, after, layout, next(x for x in layout.viewports() if x.dxf.id > 1)


def _check(src, doc):
    other = src.with_name("after.dxf")
    doc.saveas(other)
    return verify_dxf_structural_equivalence(src, other, compare_edit_geometry=True)


@pytest.mark.parametrize(("field", "value"), [
    ("plot_rotation", 2), ("plot_type", 1), ("plot_paper_units", 0),
    ("paper_width", 420), ("paper_height", 297), ("bottom_margin", 8),
    ("plot_origin_x_offset", 4.5), ("scale_numerator", 2), ("plot_window_x1", 20),
])
def test_layout_change_with_same_viewports_fails(tmp_path, field, value):
    source, doc, page, _ = _drawing(tmp_path, window=field.startswith("plot_window_"))
    setattr(page.dxf, field, value)
    report = _check(source, doc)
    assert report.status == "failed"
    issue = next(i for i in report.issues if i.code == "ROUNDTRIP_PAPERSPACE_SETUP_DRIFT")
    assert issue.details["layout"] == "样图" and issue.details["fields"]
    assert report.before_summary["edit_geometry_digest"] != report.after_summary["edit_geometry_digest"]


@pytest.mark.parametrize(("field", "value"), [
    ("view_twist_angle", 30), ("view_target_point", (12, 0, 2)), ("view_direction_vector", (0, -1, 0)),
])
def test_floating_view_transform_changes_fail_at_the_same_scale(tmp_path, field, value):
    source, doc, _, vp = _drawing(tmp_path)
    setattr(vp.dxf, field, value)
    report = _check(source, doc)
    assert report.status == "failed"
    assert any(i.code == "ROUNDTRIP_PAPERSPACE_VIEWPORT_DRIFT" for i in report.issues)
    assert report.before_summary["edit_geometry_digest"] != report.after_summary["edit_geometry_digest"]


def test_only_effective_settings_of_populated_pages_are_compared(tmp_path):
    source, doc, page, vp = _drawing(tmp_path)
    page.dxf.paper_size = "Same sheet dimensions"
    page.dxf.plot_configuration_file = "OtherPrinter.pc3"
    page.dxf.scale_numerator = page.dxf.scale_denominator = 10
    page.dxf.plot_window_x2 = 100  # inactive for plot_type == 5
    vp.dxf.view_twist_angle = 360
    vp.dxf.view_direction_vector = (0, 0, 5)
    doc.layouts.get("Layout1").dxf.paper_width = 600  # empty placeholder
    report = _check(source, doc)
    assert report.status == "passed", report.issues
    assert report.before_summary["edit_geometry_digest"] == report.after_summary["edit_geometry_digest"]
