"""Verify geometry by reopening public reconstruct() output in paper millimetres."""
from pathlib import Path

import ezdxf
import pytest
from PIL import Image, ImageDraw, ImageOps
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, FloatObject, NameObject, RectangleObject
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from cad_skill_core.mechanical_trace import reconstruct

PT = 25.4 / 72


def _write(path, data, *, rotation=0, crop=None, unit=1, resources=True):
    writer = PdfWriter()
    page = writer.add_blank_page(500, 500)
    if crop:
        page.mediabox = RectangleObject((-50, -80, 450, 420))
        page.cropbox = RectangleObject(crop)
    page[NameObject("/UserUnit")] = FloatObject(unit)
    page.rotate(rotation)
    if not resources:
        del page["/Resources"]
    streams = ArrayObject()
    for commands in [data] if isinstance(data, bytes) else data:
        stream = DecodedStreamObject()
        stream.set_data(commands)
        streams.append(stream)
    page.replace_contents(streams[0] if len(streams) == 1 else streams)
    writer.write(path)


def _read(source: Path):
    out = source.parent / "out"
    result = reconstruct(source, 1, out)
    draft = out / "draft.dxf"
    if result["entities"]:
        assert result["status"] == "needs_visual_review"
        doc = ezdxf.readfile(draft)
        assert not doc.audit().has_errors
        return doc.modelspace(), result["warnings"]
    assert result["status"] == "no_geometry"
    assert not draft.exists()
    return [], result["warnings"]


def _points(line):
    return tuple(round(c / PT, 5) for p in (line.dxf.start, line.dxf.end) for c in (p.x, p.y))


@pytest.mark.parametrize("op", [b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*"])
def test_filled_subpaths_have_all_edges(tmp_path, op):
    pdf = tmp_path / "filled.pdf"
    _write(pdf, b"10 10 m 20 10 l 20 20 l 30 30 m 40 30 l 40 40 l " + op + b"\n")
    space, warnings = _read(pdf)
    assert len(space) == 6
    assert {(20, 20, 10, 10), (40, 40, 30, 30)} <= {_points(e) for e in space}
    assert any("Fills" in warning for warning in warnings)


def test_stroke_without_resources_does_not_close_or_paint_empty_fill(tmp_path):
    pdf = tmp_path / "stroke.pdf"
    _write(pdf, b"10 10 m 20 10 l 20 20 l S 25 30 m 40 30 l f 40 40 10 10 re n\n",
           resources=False)
    space, _ = _read(pdf)
    assert [_points(e) for e in space] == [(10, 10, 20, 10), (20, 10, 20, 20)]


def test_content_stream_array_keeps_path_transform_and_dash_state(tmp_path):
    pdf = tmp_path / "split.pdf"
    _write(pdf, [b"q 2 0 0 2 20 30 cm [5 3] 0 d 0 10 m", b"80 50 l S Q 10 40 m 20 40 l S"])
    space, _ = _read(pdf)
    assert [(_points(e), e.dxf.layer) for e in space] == [
        ((20, 50, 180, 130), "DASHED_SOURCE"), ((10, 40, 20, 40), "VECTOR"),
    ]


def test_collapsed_fills_and_zero_length_splines_are_not_geometry(tmp_path):
    pdf = tmp_path / "collapsed.pdf"
    _write(pdf, b"10 10 20 0 re f 60 60 0 25 re f 50 50 m 75 75 l 100 100 l f "
                b"0 0 0 0 10 20 cm 0 0 m 10 20 30 40 50 60 c S\n")
    space, _ = _read(pdf)
    assert not space


@pytest.mark.parametrize(("rotation", "expected"), [
    (0, (40, 120, 360, 40)), (90, (120, 360, 40, 40)),
    (180, (360, 140, 40, 220)), (270, (140, 40, 220, 360)),
])
def test_rotation_userunit_and_offset_crop(tmp_path, rotation, expected):
    pdf = tmp_path / "rotated.pdf"
    _write(pdf, b"60 110 m 220 70 l S 20 20 m 30 30 l S\n",
           rotation=rotation, unit=2, crop=(40, 50, 240, 180))
    space, _ = _read(pdf)
    assert [_points(e) for e in space] == [expected]


def test_clip_intersection_is_scoped_without_spurious_frame(tmp_path):
    pdf = tmp_path / "clip.pdf"
    data = (b"q 30 60 30 40 re W n 0 70 m 300 70 l S 0 120 m 300 120 l S Q "
            b"q 0.5 0 0 0.5 0 50 cm 0 50 m 600 50 l S Q\n")
    _write(pdf, data, crop=(40, 50, 240, 180))
    space, _ = _read(pdf)
    assert [_points(e) for e in space] == [(0, 20, 20, 20), (0, 25, 200, 25)]


@pytest.mark.parametrize(("mask", "expected"), [
    (b"10 10 m 60 10 l 10 60 l h W", [(10, 40, 30, 40)]),
    (b"10 10 100 100 re 20 20 50 50 re W*", [(10, 40, 20, 40), (70, 40, 110, 40)]),
    (b"10 10 100 100 re 20 20 50 50 re W", [(10, 40, 110, 40)]),
    (b"10 10 100 100 re 70 20 -50 50 re W", [(10, 40, 20, 40), (70, 40, 110, 40)]),
    (b"10 40 m 110 40 l 60 100 l h W", [(10, 40, 110, 40)]),
    (b"10 10 20 60 re 70 10 40 60 re W*", [(10, 40, 30, 40), (70, 40, 110, 40)]),
    (b"10 10 m 40 40 l 10 70 l 70 70 l 70 10 l h W", [(40, 40, 70, 40)]),
])
def test_polygon_clip_and_holes_preserve_pdf_winding_rules(tmp_path, mask, expected):
    pdf = tmp_path / "mask.pdf"
    _write(pdf, b"q " + mask + b" n 0 40 m 120 40 l S Q\n")
    space, _ = _read(pdf)
    assert [_points(e) for e in space] == expected


def test_implicit_clip_closure_nested_masks_and_restore(tmp_path):
    pdf = tmp_path / "overlap.pdf"
    _write(pdf, b"q 10 10 m 110 10 l 10 110 l W n "
                b"q 0 0 120 120 re 30 20 20 60 re W* n 120 40 m 0 40 l S Q "
                b"0 30 m 120 30 l S Q 0 20 m 120 20 l S\n")
    space, _ = _read(pdf)
    assert [_points(e) for e in space] == [
        (80, 40, 50, 40), (30, 40, 10, 40), (10, 30, 90, 30), (0, 20, 120, 20),
    ]


def test_clip_subpaths_cancel_or_leave_no_area(tmp_path):
    pdf = tmp_path / "empty_clip.pdf"
    _write(pdf, b"q 10 10 100 100 re 10 10 100 100 re W* n 0 40 m 120 40 l S Q "
                b"10 10 m 110 110 l W n 0 40 m 120 40 l S\n")
    space, _ = _read(pdf)
    assert not space


def test_polygon_hole_splits_bezier_preserving_control_points(tmp_path):
    pdf = tmp_path / "split_curve.pdf"
    _write(pdf, b"0 0 120 100 re 30 5 60 90 re W* n 0 40 m 40 80 80 0 120 40 c S\n")
    space, _ = _read(pdf)
    assert [e.dxftype() for e in space] == ["SPLINE", "SPLINE"]
    assert [c / PT for e in space for p in e.control_points for c in p[:2]] == pytest.approx([
        0, 40, 10, 50, 20, 52.5, 30, 51.25,
        90, 28.75, 100, 27.5, 110, 30, 120, 40,
    ])


def test_curved_clip_trims_stroke_without_tracing_clip_boundary(tmp_path):
    pdf = tmp_path / "round_window.pdf"
    canvas = Canvas(str(pdf), pagesize=(200, 200))
    clip = canvas.beginPath()
    clip.circle(80, 80, 50)
    canvas.clipPath(clip, stroke=0, fill=0)
    canvas.line(0, 110, 160, 110)
    canvas.save()
    space, warnings = _read(pdf)
    assert len(space) == 1 and _points(space[0]) == pytest.approx((40, 110, 120, 110), abs=.04)
    assert any("Curved clip" in w for w in warnings)


def test_excessive_clip_subdivision_is_rejected_before_allocation(tmp_path):
    pdf = tmp_path / "huge_clip.pdf"
    _write(pdf, b"0 0 m 0 500000000 200 500000000 200 0 c h W n 0 10 m 100 10 l S\n")
    with pytest.raises(ValueError, match="clipping path too complex"):
        reconstruct(pdf, 1, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_crop_trims_bezier_without_replacing_it_with_a_chord(tmp_path):
    pdf = tmp_path / "bezier.pdf"
    _write(pdf, b"0 50 m 50 150 100 -50 150 50 c S\n", crop=(30, 0, 90, 150))
    space, _ = _read(pdf)
    assert len(space) == 1 and space[0].dxftype() == "SPLINE"
    # x(t) = 150*t, so the visible subcurve spans t = 0.2 to 0.6.
    coords = [c / PT for p in space[0].control_points for c in p[:2]]
    assert coords == pytest.approx([0, 78.8, 20, 80.4, 40, 53.2, 60, 35.6])


def test_form_bounding_box_and_clip_do_not_leak_to_parent(tmp_path):
    pdf = tmp_path / "form.pdf"
    canvas = Canvas(str(pdf), pagesize=(400, 400))
    canvas.beginForm("detail", 0, 0, 20, 20)
    canvas.line(-20, 10, 80, 10)
    canvas.endForm()
    canvas.translate(80, 40)
    canvas.scale(2, 2)
    canvas.doForm("detail")
    canvas.line(0, 40, 80, 40)
    canvas.save()
    space, _ = _read(pdf)
    assert [_points(e) for e in space] == [(80, 60, 120, 60), (80, 120, 240, 120)]


def test_form_bounding_box_preserves_sheared_edges(tmp_path):
    pdf = tmp_path / "shear.pdf"
    canvas = Canvas(str(pdf), pagesize=(400, 400))
    canvas.beginForm("detail", 0, 0, 20, 20)
    canvas.line(-20, 10, 80, 10)
    canvas.endForm()
    canvas.transform(1, 0, 1, 1, 50, 50)
    canvas.doForm("detail")
    canvas.line(-20, 40, 80, 40)
    canvas.save()
    space, _ = _read(pdf)
    assert [_points(e) for e in space] == [(60, 60, 80, 60), (70, 90, 170, 90)]


def test_text_page_with_white_background_and_invisible_paths(tmp_path):
    pdf = tmp_path / "notes.pdf"
    canvas = Canvas(str(pdf), pagesize=(300, 200))
    canvas.setFillColorRGB(1, 1, 1)
    canvas.rect(0, 0, 300, 200, stroke=0, fill=1)
    canvas.saveState()
    canvas.setStrokeAlpha(0)
    canvas.line(40, 100, 160, 100)
    canvas.restoreState()
    canvas.setFillColorRGB(0, 0, 0)
    canvas.drawString(50, 50, "Use the dimension schedule")
    canvas.save()
    space, warnings = _read(pdf)
    assert not space
    assert any("text" in w.lower() for w in warnings)


def _scan(junctions=False):
    image = Image.new("L", (80, 40), 255)
    draw = ImageDraw.Draw(image)
    draw.line((5, 10, 75, 10), fill=0)
    if junctions:
        for x in (25, 28):
            draw.line((x, 5, x, 35), fill=0)
        draw.line((70, 35, 72, 35), fill=0)  # isolated speck
    return image


def test_short_scan_bridge_kept_without_isolated_noise(tmp_path):
    pdf = tmp_path / "scan.pdf"
    canvas = Canvas(str(pdf), pagesize=(500, 500))
    canvas.drawImage(ImageReader(_scan(junctions=True)), 12, 18, 240, 80)
    canvas.save()
    space, _ = _read(pdf)
    assert len(space) == 7
    assert (88.5, 77, 97.5, 77) in {_points(e) for e in space}
    assert all(e.dxf.layer == "SCAN_ESTIMATE" for e in space)


def test_scan_respects_a_clipped_out_detail_window(tmp_path):
    pdf = tmp_path / "window.pdf"
    canvas = Canvas(str(pdf), pagesize=(500, 500))
    clip = canvas.beginPath()
    clip.rect(0, 0, 500, 500)
    clip.rect(60, 30, 60, 70)
    canvas.clipPath(clip, stroke=0, fill=0, fillMode=0)
    canvas.drawInlineImage(_scan(), 12, 18, 240, 80)
    canvas.save()
    space, _ = _read(pdf)
    assert [_points(e) for e in space] == [(28.5, 77, 58.5, 77), (121.5, 77, 238.5, 77)]


@pytest.mark.parametrize(("mode", "expected"), [
    (0, [(223, 28.5, 223, 58.5), (223, 91.5, 223, 130.5)]),
    (1, [(223, 28.5, 223, 130.5)]),
])
def test_rotated_dark_scan_uses_only_visible_pixels_for_polarity(tmp_path, mode, expected):
    pdf = tmp_path / "inverse.pdf"
    canvas = Canvas(str(pdf), pagesize=(500, 500))
    canvas.translate(300, 0)
    canvas.rotate(90)
    clip = canvas.beginPath()
    clip.rect(24, 18, 108, 80)
    clip.rect(60, 30, 30, 70)
    canvas.clipPath(clip, stroke=0, fill=0, fillMode=mode)
    scan = ImageOps.invert(_scan())
    # White paper outside the clip must not bias the visible dark field.
    ImageDraw.Draw(scan).rectangle((40, 0, 79, 39), fill=255)
    canvas.drawImage(ImageReader(scan), 12, 18, 240, 80)
    canvas.save()
    space, _ = _read(pdf)
    assert [_points(e) for e in space] == expected


@pytest.mark.parametrize("inline", [True, False])
def test_nested_scan_respects_clip_and_image_orientation(tmp_path, inline):
    pdf = tmp_path / "detail.pdf"
    canvas = Canvas(str(pdf), pagesize=(500, 500))
    canvas.beginForm("scan", 0, 0, 120, 100)
    if inline:
        canvas.drawInlineImage(_scan(), 12, 18, 240, 80)
    else:
        canvas.drawImage(ImageReader(_scan()), 12, 18, 240, 80)
    canvas.endForm()
    canvas.translate(10, 20)
    canvas.doForm("scan")
    canvas.save()
    space, warnings = _read(pdf)
    assert [_points(e) for e in space] == [(38.5, 97, 128.5, 97)]
    assert all(e.dxf.layer == "SCAN_ESTIMATE" for e in space)
    assert any("Raster" in w for w in warnings)


def test_rotated_inline_images_are_transformed_independently(tmp_path):
    pdf = tmp_path / "rotated_scan.pdf"
    canvas = Canvas(str(pdf), pagesize=(500, 500))
    canvas.setPageRotation(90)
    for y in (18, 90):
        canvas.drawInlineImage(_scan(), 12, y, 240, 80)
    canvas.save()
    space, _ = _read(pdf)
    assert [_points(e) for e in space] == [(77, 471.5, 77, 261.5), (149, 471.5, 149, 261.5)]


def test_oversized_inline_image_rejected_before_decode(tmp_path):
    pdf = tmp_path / "oversized.pdf"
    _write(pdf, b"q 10 0 0 10 10 10 cm BI /W 8001 /H 5000 /CS /G /BPC 8 /F /AHx ID 00> EI Q\n")
    with pytest.raises(ValueError, match="raster pixel limit"):
        reconstruct(pdf, 1, tmp_path / "out")
    assert not (tmp_path / "out" / "draft.dxf").exists()
