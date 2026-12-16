"""Model-space sheets declare their physical size only after successful layout."""

import ezdxf
import pytest
from pypdf import PdfReader

from cad_skill_core.cad_drivers import vector_pdf_delivery as plots
from cad_skill_core.geometry.dxf_writer import write_dxf
from cad_skill_core.layout.annotations import apply_annotations
from cad_skill_core.layout.plan import plan_layout
from cad_skill_core.modeling3d import Model3DSpec, project_model3d_to_drawing_spec
from cad_skill_core.pipeline import PipelineOptions, _resolve_fonts
from cad_skill_core.standards.profile import load_standard


def _sheet(tmp_path, size="A3", orientation="landscape"):
    model = Model3DSpec.model_validate({
        "schema_version": "1.0",
        "project": {"name": "Box", "drawing_number": "P1"},
        "body": {"kind": "box", "width": 42, "depth": 24, "height": 12, "source_id": "src"},
        "provenance": [{"id": "src", "file": "a.md", "locator": "1", "confidence": 1.0}],
    })
    spec = project_model3d_to_drawing_spec(model, sheet_size=size, scale="1:2")
    spec.sheet.orientation = orientation
    standard = load_standard("gb-mechanical")
    fonts = _resolve_fonts(spec, PipelineOptions())
    path = tmp_path / "generated.dxf"
    write_dxf(spec, standard, fonts, path)
    doc = ezdxf.readfile(path)
    apply_annotations(doc, plan_layout(spec, standard), spec, standard, fonts)
    doc.saveas(path)
    return path


def _size(path):
    box = PdfReader(path).pages[0].mediabox
    return tuple(float(x) * 25.4 / 72 for x in (box.width, box.height))


@pytest.mark.parametrize("size,orientation,expected", [
    ("A3", "landscape", (420, 297)),
    ("A3", "portrait", (297, 420)),
    ("A4", "landscape", (297, 210)),
])
def test_generated_sheet_and_readback_preserve_scale(tmp_path, size, orientation, expected):
    src = _sheet(tmp_path, size, orientation)
    primary = tmp_path / "primary.pdf"
    result = plots.export_dxf_vector_pdf_with_ctb(src, primary)
    assert _size(primary) == pytest.approx(expected, abs=0.01)
    assert result["pages"][0]["coord_to_mm"] == 1
    assert plots._collect_layout_plot_expectations(src, ["Model"])[0] == [expected]
    assert result["pages"][0]["bounds_mm"] == pytest.approx((10, 10, expected[0] - 10, expected[1] - 10))
    pytest.importorskip("matplotlib")
    doc = ezdxf.readfile(src)
    del doc.ezdxf_metadata()["CAD_SKILL_MODEL_SHEET_MM_V1"]
    readback = tmp_path / "readback.dxf"
    doc.saveas(readback)
    secondary = tmp_path / "secondary.pdf"
    plots._export_dxf_matplotlib_pdf(readback, secondary, pages_meta=result["pages"])
    assert _size(secondary) == pytest.approx(expected, abs=0.01)


@pytest.mark.parametrize("marker", [None, "NaNx297", "420x-1", "999999999x999999999"])
def test_unmarked_or_invalid_model_keeps_content_sized_output(tmp_path, marker):
    doc = ezdxf.new("R2018", units=4)
    if marker:
        doc.ezdxf_metadata()["CAD_SKILL_MODEL_SHEET_MM_V1"] = marker
    doc.modelspace().add_lwpolyline([(10, 10), (410, 10), (410, 287), (10, 287)], close=True)
    doc.modelspace().add_text("A3", height=4, dxfattribs={"insert": (30, 30)})
    src, dst = tmp_path / "other.dxf", tmp_path / "other.pdf"
    doc.saveas(src)
    plots.export_dxf_vector_pdf_with_ctb(src, dst)
    assert _size(dst) == pytest.approx((412, 289), abs=0.01)
    assert plots._collect_layout_plot_expectations(src, ["Model"])[0] == [None]


def test_existing_paperspace_keeps_its_own_page(tmp_path):
    doc = ezdxf.new("R2018", units=4)
    doc.ezdxf_metadata()["CAD_SKILL_MODEL_SHEET_MM_V1"] = "420x297"
    paper = doc.layouts.new("Paper")
    paper.page_setup(size=(297, 210), margins=(0, 0, 0, 0), units="mm")
    paper.add_line((10, 10), (30, 10))
    src, dst = tmp_path / "layout.dxf", tmp_path / "layout.pdf"
    doc.saveas(src)
    plots.export_dxf_vector_pdf_with_ctb(src, dst, layout_name="Paper")
    assert _size(dst) == pytest.approx((297, 210), abs=0.01)


def test_stale_model_sheet_cannot_clip_revised_geometry(tmp_path):
    src = _sheet(tmp_path)
    doc = ezdxf.readfile(src)
    doc.ezdxf_metadata()["CAD_SKILL_MODEL_SHEET_MM_V1"] = "594x420"
    with pytest.raises(ValueError, match="bounds conflict"):
        plots.export_dxf_vector_pdf_with_ctb(src, tmp_path / "stale.pdf", doc=doc)
    doc.ezdxf_metadata()["CAD_SKILL_MODEL_SHEET_MM_V1"] = "420x297"
    doc.modelspace().add_line((30, 50), (480, 50))
    with pytest.raises(ValueError, match="bounds conflict"):
        plots.export_dxf_vector_pdf_with_ctb(src, tmp_path / "clipped.pdf", doc=doc)


def test_replot_rechecks_readback_before_using_primary_sheet(tmp_path):
    pytest.importorskip("matplotlib")
    src = _sheet(tmp_path)
    result = plots.export_dxf_vector_pdf_with_ctb(src, tmp_path / "primary.pdf")
    doc = ezdxf.readfile(src)
    del doc.ezdxf_metadata()["CAD_SKILL_MODEL_SHEET_MM_V1"]
    doc.modelspace().add_text("Outside", height=5, dxfattribs={"insert": (416, 110)})
    readback = tmp_path / "readback.dxf"
    doc.saveas(readback)
    with pytest.raises(ValueError, match="bounds conflict"):
        plots._export_dxf_matplotlib_pdf(readback, tmp_path / "clipped.pdf", pages_meta=result["pages"])
