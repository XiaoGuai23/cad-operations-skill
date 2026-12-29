"""PPTX trace tests with small DrawingML packages, no Office required."""
from io import BytesIO
from zipfile import ZipFile

import ezdxf
from PIL import Image, ImageDraw
import pytest

from cad_skill_core.mechanical_trace import Sheet, reconstruct
from cad_skill_core.sheet_pptx import extract


REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
STRICT_REL = "http://purl.oclc.org/ooxml/officeDocument/relationships"
LINE = """<p:cxnSp><p:spPr><a:xfrm>
    <a:off x="360000" y="360000"/><a:ext cx="720000" cy="0"/>
    </a:xfrm><a:prstGeom prst="line"/></p:spPr></p:cxnSp>"""


def deck(tmp_path, shapes, *, rel=REL, image=None, img_rel='Target="../media/scan.png"'):
    # Slide 9 comes first in the sequence, independent of ZIP and .rels order.
    root = "http://purl.oclc.org/ooxml" if rel == STRICT_REL else "http://schemas.openxmlformats.org"
    version = "" if rel == STRICT_REL else "/2006"
    ns = (f'xmlns:r="{rel}" xmlns:p="{root}/presentationml{version}/main" '
          f'xmlns:a="{root}/drawingml{version}/main"')
    source = tmp_path / "trace.pptx"
    with ZipFile(source, "w") as package:
        package.writestr("ppt/presentation.xml", f"""<p:presentation {ns}><p:sldIdLst>
            <p:sldId id="257" r:id="last"/><p:sldId id="256" r:id="first"/>
            </p:sldIdLst><p:sldSz cx="7200000" cy="3600000"/></p:presentation>""")
        package.writestr("ppt/_rels/presentation.xml.rels", """<Relationships>
            <Relationship Id="first" Target="slides/slide1.xml"/>
            <Relationship Id="last" Target="/ppt/slides/slide9.xml"/></Relationships>""")
        for index, content in ((1, LINE), (9, shapes)):
            package.writestr(f"ppt/slides/slide{index}.xml", f"""<p:sld {ns}><p:cSld>
                <p:spTree>{content}</p:spTree></p:cSld></p:sld>""")
        package.writestr("ppt/slides/_rels/slide9.xml.rels", f"""<Relationships>
            <Relationship Id="img" {img_rel}/></Relationships>""")
        if image is not None:
            package.writestr("ppt/media/scan.png", image)
    return source


def scan():
    image = Image.new("L", (400, 300), 255)
    ImageDraw.Draw(image).ellipse((140, 40, 260, 160), outline=0, width=3)
    buf = BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def picture(fill="", *, width=1440000, geometry="rect"):
    return f"""<p:pic><p:blipFill><a:blip r:embed="img"/>{fill}</p:blipFill>
        <p:spPr><a:xfrm><a:off x="360000" y="720000"/><a:ext cx="{width}" cy="1080000"/>
        </a:xfrm><a:prstGeom prst="{geometry}"/></p:spPr></p:pic>"""


@pytest.mark.parametrize("rel", [REL, STRICT_REL])
def test_slide_order_nested_group_and_flips(tmp_path, rel):
    source = deck(tmp_path, """<p:grpSp><p:grpSpPr><a:xfrm flipH="1">
        <a:off x="720000" y="360000"/><a:ext cx="1440000" cy="1080000"/>
        <a:chOff x="100" y="200"/><a:chExt cx="400" cy="300"/></a:xfrm></p:grpSpPr>
        <p:grpSp><p:grpSpPr><a:xfrm rot="5400000">
        <a:off x="100" y="200"/><a:ext cx="200" cy="100"/>
        <a:chOff x="10" y="10"/><a:chExt cx="100" cy="100"/></a:xfrm></p:grpSpPr>
        <p:cxnSp><p:spPr><a:xfrm><a:off x="10" y="10"/><a:ext cx="100" cy="0"/>
        </a:xfrm><a:prstGeom prst="line"/></p:spPr></p:cxnSp></p:grpSp></p:grpSp>""", rel=rel)
    for page, start, end in [(1, (45, 95), (45, 75)), (2, (10, 90), (30, 90))]:
        folder = tmp_path / str(page)
        report = reconstruct(source, page, folder)
        assert report["entities"] == {"LINE": 1}
        line = ezdxf.readfile(folder / "draft.dxf").modelspace()[0].dxf
        assert tuple(line.start)[:2] == pytest.approx(start)
        assert tuple(line.end)[:2] == pytest.approx(end)


@pytest.mark.parametrize("xf, valid", [
    ("<a:xfrm/>", True),
    ('<a:xfrm rot="5400000"/>', False),
    ('<a:xfrm><a:off x="100" y="100"/></a:xfrm>', False),
])
def test_root_empty_transform_is_identity_but_partial_is_not(tmp_path, xf, valid):
    contents = f"<p:grpSpPr>{xf}</p:grpSpPr>" + LINE + picture()
    report = reconstruct(deck(tmp_path, contents, image=scan()), 1, tmp_path / "check")
    if valid:
        assert report["layers"]["VECTOR"] == 1
        assert report["layers"]["SCAN_ESTIMATE"] > 0
    else:
        assert report["status"] == "no_geometry"
        assert any("Invalid group" in item for item in report["warnings"])


@pytest.mark.parametrize("number", [0, 3])
def test_invalid_slide_number_is_rejected(tmp_path, number):
    with pytest.raises(ValueError, match="slide"):
        extract(deck(tmp_path, LINE), number, Sheet())


@pytest.mark.parametrize("border", ["", "<a:ln><a:noFill/></a:ln>"])
def test_hidden_content_and_transparent_text_box_are_not_outlines(tmp_path, border):
    hidden = LINE.replace("<p:spPr>", '<p:nvCxnSpPr><p:cNvPr hidden="1"/></p:nvCxnSpPr><p:spPr>')
    text = f"""<p:sp><p:nvSpPr><p:cNvSpPr txBox="1"/></p:nvSpPr><p:spPr>
        <a:xfrm><a:off x="0" y="0"/><a:ext cx="360000" cy="360000"/></a:xfrm>
        <a:prstGeom prst="rect"/><a:noFill/>{border}</p:spPr>
        <p:txBody><a:p><a:r><a:t>Ø25</a:t></a:r></a:p></p:txBody></p:sp>"""
    report = reconstruct(deck(tmp_path, LINE + hidden + text), 1, tmp_path / "out")
    assert report["entities"] == {"LINE": 1}
    assert any("text" in item for item in report["warnings"])


@pytest.mark.parametrize(("fill", "width", "x"), [
    ('<a:srcRect l="25%"/><a:stretch><a:fillRect l="25%"/></a:stretch>', 1440000, 30),
    ('<a:srcRect l="25000"/><a:stretch><a:fillRect l="25000"/></a:stretch>', 1440000, 30),
    ('<a:srcRect l="-25000"/>', 1800000, 40),
])
def test_picture_cropping_and_placement(tmp_path, fill, width, x):
    source = deck(tmp_path, picture(fill, width=width), image=scan())
    report = reconstruct(source, 1, tmp_path / "out")
    assert report["entities"] == {"CIRCLE": 1}
    circle = ezdxf.readfile(tmp_path / "out" / "draft.dxf").modelspace()[0].dxf
    assert circle.layer == "SCAN_ESTIMATE"
    assert tuple(circle.center)[:2] == pytest.approx((x, 70), abs=.15)
    assert circle.radius == pytest.approx(5.9, abs=.15)


@pytest.mark.parametrize(("shape", "image"), [
    (picture(), None),
    (picture(), b"broken picture"),
    (picture('<a:srcRect l="99999"/>'), scan()),
    (picture("<a:tile/>"), scan()),
    (picture(geometry="ellipse"), scan()),
])
def test_broken_or_unsupported_picture_keeps_sibling_vectors(tmp_path, shape, image):
    source = deck(tmp_path, LINE + shape, image=image)
    report = reconstruct(source, 1, tmp_path / "out")
    assert report["entities"] == {"LINE": 1}
    assert report["warnings"]


def test_root_group_offset_and_incomplete_child_transform(tmp_path):
    group = """<p:grpSpPr><a:xfrm>
        <a:off x="72000" y="108000"/><a:ext cx="7200000" cy="3600000"/>
        <a:chOff x="0" y="0"/><a:chExt cx="7200000" cy="3600000"/>
        </a:xfrm></p:grpSpPr>"""
    bad = LINE.replace('<a:ext cx="720000" cy="0"/>', "")
    source = deck(tmp_path, group + LINE + bad)
    report = reconstruct(source, 1, tmp_path / "out")
    assert report["entities"] == {"LINE": 1}
    assert report["warnings"]
    line = ezdxf.readfile(tmp_path / "out" / "draft.dxf").modelspace()[0].dxf
    assert tuple(line.start)[:2] == pytest.approx((12, 87))


def test_external_picture_does_not_resolve_to_archive_member(tmp_path):
    source = deck(tmp_path, LINE + picture(), image=scan(),
                  img_rel='Target="../media/scan.png" TargetMode="External"')
    report = reconstruct(source, 1, tmp_path / "out")
    assert report["entities"] == {"LINE": 1}
    assert report["warnings"]


def test_rectangular_picture_fill_preserves_scan_and_explicit_border(tmp_path):
    source = deck(tmp_path, """<p:sp><p:spPr>
        <a:xfrm><a:off x="0" y="0"/><a:ext cx="1440000" cy="1080000"/></a:xfrm>
        <a:prstGeom prst="rect"/><a:blipFill><a:blip r:embed="img"/>
        <a:stretch><a:fillRect/></a:stretch></a:blipFill>
        <a:ln><a:solidFill><a:srgbClr val="000000"/></a:solidFill></a:ln>
        </p:spPr></p:sp>""", rel=STRICT_REL, image=scan())
    report = reconstruct(source, 1, tmp_path / "out")
    assert report["entities"] == {"LINE": 4, "CIRCLE": 1}


@pytest.mark.parametrize("path", [
    '<a:path><a:moveTo/></a:path>',
    '<a:path w="formula" h="10"/>',
    '<a:path><a:moveTo><a:pt x="0" y="0"/></a:moveTo><a:cubicBezTo/></a:path>',
])
def test_malformed_freeform_does_not_discard_other_shapes(tmp_path, path):
    shape = f"""<p:sp><p:spPr>
        <a:xfrm><a:off x="0" y="0"/><a:ext cx="1440000" cy="1080000"/></a:xfrm>
        <a:custGeom><a:pathLst>{path}</a:pathLst></a:custGeom></p:spPr></p:sp>"""
    report = reconstruct(deck(tmp_path, shape + LINE), 1, tmp_path / "out")
    assert report["entities"] == {"LINE": 1}
    assert report["warnings"]


def test_slide_edge_trims_strokes_without_inventing_a_border(tmp_path):
    line = LINE.replace('x="360000"', 'x="-360000"')
    rect = """<p:sp><p:spPr>
        <a:xfrm><a:off x="6840000" y="360000"/><a:ext cx="720000" cy="720000"/></a:xfrm>
        <a:prstGeom prst="rect"/></p:spPr></p:sp>"""
    off_page = LINE.replace('x="360000"', 'x="7560000"')
    source = deck(tmp_path, line + rect + off_page)
    report = reconstruct(source, 1, tmp_path / "out")
    assert report["entities"] == {"LINE": 4}
    space = ezdxf.readfile(tmp_path / "out" / "draft.dxf").modelspace()
    segments = {tuple(round(v, 5) for p in (e.dxf.start, e.dxf.end) for v in (p.x, p.y))
                for e in space}
    assert segments == {(0, 90, 10, 90), (190, 90, 200, 90),
                        (200, 70, 190, 70), (190, 70, 190, 90)}


def test_picture_part_outside_slide_does_not_create_geometry(tmp_path):
    # Only the final 5 mm of the bitmap fall on the slide. The circle is off-page.
    shape = picture().replace('x="360000"', 'x="-1260000"')
    source = deck(tmp_path, shape, image=scan())
    report = reconstruct(source, 1, tmp_path / "out")
    assert report["status"] == "no_geometry"
    assert report["warnings"]
    assert not (tmp_path / "out" / "draft.dxf").exists()
