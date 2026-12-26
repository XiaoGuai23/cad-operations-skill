import ezdxf
import pytest
from PIL import Image, ImageDraw

from cad_skill_core.inspection.rubric_scorer import score_dxf_drawing


def _scan(tmp_path):
    image = Image.new("RGB", (200, 120), "white")
    draw = ImageDraw.Draw(image)
    draw.line((10, 60, 190, 60), fill="black", width=2)
    draw.ellipse((80, 35, 120, 75), outline="black", width=2)
    png = tmp_path / "scan.png"
    pdf = tmp_path / "scan.pdf"
    image.save(png)
    # Draw an image XObject (no text). This also works without a Pillow JPEG codec.
    from reportlab.pdfgen.canvas import Canvas
    canvas = Canvas(str(pdf), pagesize=image.size)
    canvas.drawImage(str(png), 0, 0, *image.size)
    canvas.showPage()
    canvas.save()
    return png, pdf


def _pid(doc):
    model = doc.modelspace()
    model.add_line((0, 0), (40, 0))
    model.add_line((60, 0), (100, 0))
    valve = doc.blocks.new("VALVE")
    valve.add_lwpolyline([(0, -5), (10, 0), (0, 5)], close=True)
    valve.add_lwpolyline([(20, -5), (10, 0), (20, 5)], close=True)
    model.add_blockref("VALVE", (40, 0))
    model.add_text("V-101", dxfattribs={"insert": (40, 10), "height": 2.5})


@pytest.mark.parametrize("reference", ["image", "pdf", "nested_image", "ole", "paperspace"])
def test_score_rejects_reference_even_with_native_pid(tmp_path, reference):
    png, pdf = _scan(tmp_path)
    doc = ezdxf.new("R2013")
    _pid(doc)
    if reference == "pdf":
        definition = doc.add_underlay_def(str(pdf), fmt="pdf", name="1")
        doc.modelspace().add_underlay(definition)
    elif reference == "ole":
        doc.modelspace().new_entity("OLE2FRAME", {})
    else:
        definition = doc.add_image_def(str(png), (200, 120))
        target = doc.modelspace()
        if reference == "paperspace":
            target = doc.layout()
        if reference == "nested_image":
            target = doc.blocks.new("SCAN")
            outer = doc.blocks.new("OUTER")
            outer.add_blockref("SCAN", (0, 0))
            doc.modelspace().add_blockref("OUTER", (0, 0))
        target.add_image(definition, (0, 0), (200, 120))
    path = tmp_path / "drawing.dxf"
    doc.saveas(path)
    result = score_dxf_drawing(path)
    assert result.grade == "D"
    assert result.total_score < 60
    assert result.to_dict()["native_editability"]["passed"] is False


def test_native_pid_block_geometry_is_counted(tmp_path):
    doc = ezdxf.new("R2013")
    _pid(doc)
    path = tmp_path / "drawing.dxf"
    doc.saveas(path)
    evidence = score_dxf_drawing(path).to_dict()["native_editability"]
    assert evidence["passed"] is True
    assert evidence["native_geometry_count"] == 4
    assert evidence["native_entity_ratio"] == 1.0

@pytest.mark.parametrize("tier", ["light", "delivery"])
def test_acceptance_rejects_scanned_pdf_underlay(tmp_path, tier):
    from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance

    _, pdf = _scan(tmp_path)
    doc = ezdxf.new("R2013")
    doc.modelspace().add_underlay(doc.add_underlay_def(str(pdf), fmt="pdf", name="1"))
    path = tmp_path / "drawing.dxf"
    doc.saveas(path)
    report = run_unified_acceptance(path, tier=tier, run_native_delivery=False)
    assert report["status"] == "failed"
    check = report["checks_by_id"]["native_editability"]
    assert check["status"] == "failed"
    assert check["evidence"]["native_geometry_count"] == 0


def test_mcp_score_without_optional_acceptance_rejects_images(tmp_path):
    from cad_skill_core.mcp.registry import call_mcp_tool
    from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox

    png, _ = _scan(tmp_path)
    doc = ezdxf.new("R2013")
    doc.modelspace().add_image(doc.add_image_def(str(png), (200, 120)), (0, 0), (200, 120))
    path = tmp_path / "drawing.dxf"
    doc.saveas(path)
    result = call_mcp_tool(MCPWorkspaceSandbox(tmp_path), "cad_score_drawing", {"dxf_path": str(path)})
    assert result["isError"] is True
    assert result["structuredContent"]["status"] == "failed"


def test_scan_pdf_without_geometry_does_not_compile(tmp_path):
    from cad_skill_core.mcp.registry import call_mcp_tool
    from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox
    from pypdf import PdfReader

    _, pdf = _scan(tmp_path)
    assert not PdfReader(pdf).pages[0].extract_text().strip()
    result = call_mcp_tool(MCPWorkspaceSandbox(tmp_path), "cad_compile_spec", {"input_paths": [str(pdf)]})
    assert result["isError"] or result["structuredContent"]["status"] == "incomplete"


def test_text_only_cad_does_not_pass_native_gate(tmp_path):
    doc = ezdxf.new("R2013")
    doc.modelspace().add_text("NOT A RECONSTRUCTED DRAWING")
    path = tmp_path / "drawing.dxf"
    doc.saveas(path)
    report = score_dxf_drawing(path).to_dict()["native_editability"]
    assert report["passed"] is False
    assert report["native_geometry_count"] == 0
    assert report["source_geometry_coverage"] is None


def test_unused_reference_does_not_distort_native_pid_count(tmp_path):
    png, _ = _scan(tmp_path)
    doc = ezdxf.new("R2013")
    _pid(doc)
    unused = doc.blocks.new("UNUSED_SCAN")
    unused.add_image(doc.add_image_def(str(png), (200, 120)), (0, 0), (200, 120))
    path = tmp_path / "drawing.dxf"
    doc.saveas(path)
    evidence = score_dxf_drawing(path).to_dict()["native_editability"]
    assert evidence["passed"] is True
    assert evidence["native_entity_ratio"] == 1.0
    assert evidence["source_geometry_coverage"] is None


@pytest.mark.parametrize("source", ["pdf", "image", "nested", "frame_only", "empty"])
def test_never_publish_a_frame_or_underlay_as_reconstructed_geometry(tmp_path, source):
    from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance

    doc = ezdxf.new("R2013")
    model = doc.modelspace()
    if source != "empty":
        doc.layers.add("图框")
        model.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True,
                             dxfattribs={"layer": "图框"})
        model.add_text("PLATE 01", dxfattribs={"height": 4, "insert": (315, 12)})
    if source == "pdf":
        _, pdf = _scan(tmp_path)
        model.add_underlay(doc.add_underlay_def(str(pdf), fmt="pdf", name="1"))
    if source in {"image", "nested"}:
        png, _ = _scan(tmp_path)
        owner = model
        if source == "nested":
            owner = doc.blocks.new(name="TEST_REFERENCE")
            model.add_blockref("TEST_REFERENCE", (1, 2))
        owner.add_image(doc.add_image_def(str(png), (200, 120)), (5, 5), (200, 120))
    src = tmp_path / "sheet.dxf"
    doc.saveas(src)
    out = tmp_path / "final"
    for tier in ("light", "delivery"):
        report = run_unified_acceptance(src, tier=tier, driver_preference="opensource",
                                        delivery_output_dir=out if tier == "delivery" else None)
        assert report["status"] == "failed"
        native = report["checks_by_id"]["native_editability"]
        assert native["status"] == "failed"
        assert native["evidence"]["native_geometry_count"] == 0
        assert report["checks_by_id"]["formal_dwg_pdf_delivery"]["evidence"].get("blocked_before_export")
    assert not list(out.glob("*.pdf")) and not list(out.glob("*.dwg"))


def test_shared_block_on_frame_and_body_counted_once(tmp_path):
    doc = ezdxf.new("R2013")
    part = doc.blocks.new("PLATE")
    part.add_circle((0, 0), 3)
    doc.layers.add("FRAME")
    doc.modelspace().add_blockref("PLATE", (0, 0), dxfattribs={"layer": "FRAME"})
    doc.modelspace().add_blockref("PLATE", (10, 10))
    doc.modelspace().add_blockref("PLATE", (20, 10))
    path = tmp_path / "shared.dxf"
    doc.saveas(path)
    native = score_dxf_drawing(path).to_dict()["native_editability"]
    assert native["passed"] and native["native_geometry_count"] == 1


def test_repeated_question_marks_fail_before_dwg_even_in_unmanaged_text(tmp_path):
    from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance

    doc = ezdxf.new("R2013")
    doc.modelspace().add_circle((0, 0), 7)
    doc.modelspace().add_text("???? 45??", dxfattribs={"height": 3})
    path = tmp_path / "bad.dxf"
    doc.saveas(path)
    rep = run_unified_acceptance(path, tier="delivery", delivery_output_dir=tmp_path / "final")
    assert rep["status"] == "failed"
    evidence = rep["checks_by_id"]["geometry_and_dimension_truth"]["evidence"]
    assert any(e["code"] == "DAMAGED_SHEET_TEXT" for e in evidence["sheet_integrity_errors"])
    assert not list((tmp_path / "final").glob("*.dwg"))
