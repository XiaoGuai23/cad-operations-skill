"""Projected pitch circles must stay editable and visibly dashed at sheet scale."""

import re
from xml.etree import ElementTree

import ezdxf
import numpy as np
from PIL import Image
from pypdf import PdfReader
import pytest

from cad_skill_core.cad_drivers.vector_pdf_delivery import export_dxf_vector_pdf_with_ctb
from cad_skill_core.geometry.dxf_writer import _add_layers, _add_linetypes, _emit_entity
from cad_skill_core.geometry.entities import CircularEntity
from cad_skill_core.rendering.preview import render_preview
from cad_skill_core.standards.profile import load_standard
from tests.helpers import RUNTIME_ROOT


def _pitch_circle(**overrides):
    fields = dict(kind="circular", center=(210.0, 148.5), radius=45.0, layer="CENTER", source_id="hlr-3d-src")
    return CircularEntity(**{**fields, **overrides})


@pytest.fixture
def sheet(tmp_path):
    doc = ezdxf.new("R2018")
    standard = load_standard(RUNTIME_ROOT / "knowledge/standards/gb-mechanical.yaml")
    _add_linetypes(doc, standard)
    _add_layers(doc, standard)
    msp = doc.modelspace()
    _emit_entity(msp, _pitch_circle())
    msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True, dxfattribs={"layer": "OUTLINE"})
    path = tmp_path / "pitch.dxf"
    doc.saveas(path)
    return path


def test_only_projected_center_circle_has_a_larger_dash_scale(sheet):
    doc = ezdxf.readfile(sheet)
    assert not doc.audit().has_errors
    msp = doc.modelspace()
    circle, = msp.query("CIRCLE")
    assert circle.dxf.radius == 45 and circle.dxf.center == (210, 148.5, 0)
    assert circle.dxf.linetype == "BYLAYER" and doc.layers.get("CENTER").dxf.linetype == "CENTER"
    assert circle.dxf.ltscale == 4 and doc.header["$LTSCALE"] == 1
    for change in ({"source_id": "another-part"}, {"layer": "OUTLINE"}, {"sweep": 180.0}):
        _emit_entity(msp, _pitch_circle(**change))
        assert not msp[-1].dxf.hasattr("ltscale")


def test_pitch_gaps_visible_in_both_sheet_previews(sheet):
    svg, png = sheet.with_suffix(".svg"), sheet.with_suffix(".png")
    render_preview(sheet, svg, png)
    # The only interior ink is the pitch circle. A solid ring would cover
    # virtually every angular bin, while a blank ring would cover none.
    with Image.open(png) as image:
        ink = np.asarray(image.convert("L")) < 180
    y, x = np.nonzero(ink)
    dy, dx = y - ink.shape[0] / 2, x - ink.shape[1] / 2
    inside = np.hypot(dy, dx) < min(ink.shape) / 3
    theta = np.arctan2(dy[inside], dx[inside])
    counts, _ = np.histogram(theta, bins=1200, range=(-np.pi, np.pi))
    assert 60 < np.count_nonzero(counts == 0) < 500
    # At the standard preview resolution short SVG pen lifts can round to zero.
    paths = ElementTree.parse(svg).iter("{http://www.w3.org/2000/svg}path")
    gaps = [float(a)**2 + float(b)**2 for path in paths
            for a, b in re.findall(r"\bm ([-\d.]+) ([-\d.]+)", path.attrib["d"])]
    assert sum(gap >= 9 for gap in gaps) >= 50


def test_vector_pdf_keeps_a_dashed_circle(sheet):
    pdf = sheet.with_suffix(".pdf")
    export_dxf_vector_pdf_with_ctb(sheet, pdf)
    operations = PdfReader(pdf).pages[0].get_contents().operations
    dash = []
    for operands, command in operations:
        if command == b"d":
            dash = operands[0]
        elif command == b"c":
            assert len(dash) == 4 and all(value > 0 for value in dash)
            break
    else:
        pytest.fail("missing vector circle in PDF")
