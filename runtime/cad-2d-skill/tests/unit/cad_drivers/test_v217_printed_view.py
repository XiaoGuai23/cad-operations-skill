"""Paper-space fidelity checks for viewport contents and plot flags."""
from pathlib import Path

import ezdxf
import pytest

from cad_skill_core.cad_drivers import vector_pdf_delivery as plots
from cad_skill_core.inspection.native_editability import check_viewport_content, matches_viewport_evidence
from cad_skill_core.rendering.vector_scene import extract_dxf_vector_scene


def _drawing(tmp_path: Path, *, off_sheet=False, plot=True):
    doc = ezdxf.new("R2010", units=4)
    doc.layers.add("FRAME", color=7)
    doc.layers.add("VIEW_EDGES", color=7)
    doc.layers.get("VIEW_EDGES").dxf.plot = int(plot)
    doc.modelspace().add_circle((100, 80), 20)
    layout = doc.layout()
    layout.page_setup(size=(420, 297), margins=(0, 0, 0, 0), units="mm")
    layout.add_lwpolyline([(5, 5), (415, 5), (415, 292), (5, 292)], close=True,
                          dxfattribs={"layer": "FRAME"})
    vp = layout.add_viewport(
        center=(210, 160), size=(380, 240),
        view_center_point=(10000, 10000) if off_sheet else (100, 80),
        view_height=240, dxfattribs={"layer": "VIEW_EDGES"},
    )
    vp.dxf.id = 2
    path = tmp_path / "paper.dxf"
    doc.saveas(path)
    return path, doc, layout


@pytest.mark.parametrize("plot", [True, False])
def test_border_plot_flag_does_not_hide_the_part_in_either_renderer(tmp_path, plot):
    path, doc, layout = _drawing(tmp_path, plot=plot)
    scene = extract_dxf_vector_scene(path, layout_name=layout.name, plot_only=True, doc=doc)
    edges = [p for p in scene["primitives"] if p.get("vp_border")]
    assert len(edges) == int(plot)
    assert check_viewport_content(doc, {layout.name: scene})[0]["projected_geometry"] == 1
    paths = []

    class Recorder:
        def plot(self, x, y, **style):
            paths.append((list(x), list(y)))

    plots._draw_viewport_edges(doc, layout, Recorder(), set())
    assert paths == ([([20, 400, 400, 20, 20], [40, 40, 280, 280, 40])] if plot else [])


def test_frame_alone_does_not_satisfy_a_plot_with_a_model_view(tmp_path):
    path, doc, layout = _drawing(tmp_path, off_sheet=True)
    scene = extract_dxf_vector_scene(path, layout_name=layout.name, plot_only=True, doc=doc)
    assert len(scene["primitives"]) >= 2
    assert check_viewport_content(doc, {layout.name: scene}) == [
        {"layout": layout.name, "visible_viewports": 1, "projected_geometry": 0}
    ]
    result = plots.run_opensource_vector_delivery_verification(
        path, tmp_path / "plot", plot_layouts=[layout.name],
    )
    assert result["status"] == "failed"
    check = result["checks"]["pdf_independent_replot_compare"]
    assert check["viewport_content"][0]["projected_geometry"] == 0
    assert check["status"] == "failed"


def test_an_old_paperspace_report_cannot_skip_the_viewport_check(tmp_path):
    path, doc, layout = _drawing(tmp_path)
    check = {}
    delivery = {
        "verification_backend": "opensource_vector_closed_loop", "plot_layouts": [layout.name],
        "checks": {"pdf_independent_replot_compare": check},
    }
    assert not matches_viewport_evidence(doc, path, delivery)
    scene = extract_dxf_vector_scene(path, layout_name=layout.name, plot_only=True, doc=doc)
    check["viewport_content"] = check_viewport_content(doc, {layout.name: scene})
    assert matches_viewport_evidence(doc, path, delivery)
    check["viewport_content"][0]["projected_geometry"] = 300
    assert not matches_viewport_evidence(doc, path, delivery)
