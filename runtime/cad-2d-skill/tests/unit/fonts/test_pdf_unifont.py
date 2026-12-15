"""Exercise the CFF fallback without installing fonts or relying on the host locale."""

from io import BytesIO

import ezdxf
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.t2CharStringPen import T2CharStringPen
from fontTools.ttLib import TTFont
import pytest
from pypdf import PdfReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfgen.canvas import Canvas

from cad_skill_core.cad_drivers import vector_pdf_delivery as plots
from cad_skill_core.electrical import diagram_engine as engine
from cad_skill_core.fonts import style_map


def _write_cff(path, *, fs_type=0, missing="", units=1000, x_advance=1000):
    chars = " X中文管母⌀Ø∅Φ±°25" + "".join(chr(0x5200 + i) for i in range(300))
    cmap = {ord(c): f"uni{ord(c):04X}" for c in chars if c not in missing}
    names = [".notdef", *cmap.values()]
    font = FontBuilder(units, isTTF=False)
    font.setupGlyphOrder(names)
    font.setupCharacterMap(cmap)
    programs = {}
    widths = {n: x_advance if n == cmap.get(ord("X")) else 1000 for n in names}
    for i, name in enumerate(names):
        pen = T2CharStringPen(widths[name], None)
        if name != cmap[32]:
            pen.moveTo((10, 0))
            pen.lineTo((300 + i, 0))
            pen.lineTo((300 + i, 700))
            pen.lineTo((10, 700))
            pen.closePath()
        programs[name] = pen.getCharString()
    font.setupCFF("Unifont", {"FamilyName": "Unifont"}, programs, {})
    font.setupHorizontalMetrics({n: (widths[n], 0) for n in names})
    font.setupHorizontalHeader(ascent=800, descent=-200)
    font.setupNameTable({"familyName": "Unifont", "styleName": "Regular", "psName": "Unifont"})
    font.setupOS2(sCapHeight=700, fsType=fs_type)
    font.setupPost()
    font.save(path)


@pytest.fixture
def isolated_fonts(tmp_path, monkeypatch):
    font = tmp_path / "unifont.otf"
    monkeypatch.setattr(style_map, "trusted_font_roots", lambda: (tmp_path,))
    monkeypatch.setattr(plots, "_CACHED_CJK_PDF_FONT_INFO", None)
    monkeypatch.setattr(plots, "_SYSTEM_CJK_TTF_CANDIDATES", ((str(font), None),))
    monkeypatch.setattr(engine, "register_reportlab_font_file", lambda *a, **kw: False)
    registered = pdfmetrics.getRegisteredFontNames
    monkeypatch.setattr(pdfmetrics, "getRegisteredFontNames",
                        lambda: [name for name in registered() if name.startswith("CADUnifont")])
    return font


@pytest.mark.parametrize("exporter", ["cff", "truetype", "vector", "sld"])
def test_embedded_font_preserves_shared_advances_in_design_units(tmp_path, monkeypatch, exporter):
    from cad_skill_core.fonts.pdf_unifont import _truetype_program, pdf_unifont

    # The repeated final advances are stored once in a compressed hmtx table.
    # A 1000-unit em would hide a mix-up between PDF and TrueType units.
    cff = tmp_path / "unifont.otf"
    _write_cff(cff, units=2048, x_advance=512)
    monkeypatch.setattr(style_map, "trusted_font_roots", lambda: (tmp_path,))
    label = "X中文管母⌀Ø∅Φ"
    if exporter != "cff":
        ttf = tmp_path / "unifont.ttf"
        with TTFont(cff) as src:
            ttf.write_bytes(_truetype_program(src, set(src.getBestCmap()), f"Advance{exporter}"))
    if exporter == "vector":
        monkeypatch.setattr(plots, "_SYSTEM_CJK_TTF_CANDIDATES", ((str(ttf), None),))
        monkeypatch.setattr(plots, "_CACHED_CJK_PDF_FONT_INFO", None)
        name = plots._ensure_cjk_pdf_font()
        assert str(pdfmetrics.getFont(name).face.filename) == str(ttf)
    elif exporter == "sld":
        name = "CADAdvanceSLD"
        assert engine.register_reportlab_font_file(name, ttf)
    else:
        font = pdf_unifont(set(label))
        assert font is not None
        name = font.fontName
        assert str(font.face.filename) == str(cff if exporter == "cff" else ttf)
    path = tmp_path / "widths.pdf"
    pdf = Canvas(str(path))
    pdf.setFont(name, 6)
    pdf.drawString(0, 10, label)
    pdf.save()
    page = PdfReader(path).pages[0]
    assert page.extract_text().strip() == label
    streams = [
        item.get_object() for item in page["/Resources"]["/Font"].values()
        if "/FontDescriptor" in item.get_object()
    ]
    assert len(streams) == 1
    obj = streams[0]
    assert sorted(set(map(float, obj["/Widths"]))) == pytest.approx([250, 1000 * 1000 / 2048])
    raw = obj["/FontDescriptor"]["/FontFile2"].get_data()
    with TTFont(BytesIO(raw)) as embedded:
        assert embedded["head"].unitsPerEm == 2048
        widths = [w for w, _ in embedded["hmtx"].metrics.values()]
        assert len(widths) >= len(label)
        assert widths.count(512) == 1 and set(widths) == {512, 1000}


def test_cff_exact_symbols_are_searchable_in_primary_and_ctb_readback(tmp_path, isolated_fonts):
    _write_cff(isolated_fonts)
    original = isolated_fonts.read_bytes()
    source, target = tmp_path / "note.dxf", tmp_path / "note.pdf"
    doc = ezdxf.new("R2018")
    label = "中文 ⌀25 Ø ∅ Φ ± °"
    doc.modelspace().add_text(label, height=5)
    doc.saveas(source)
    plots.export_dxf_vector_pdf_with_ctb(source, target)
    assert PdfReader(target).pages[0].extract_text().strip() == label
    assert plots.verify_pdf_ctb_plot_styles(source, target)["status"] == "passed"
    assert isolated_fonts.read_bytes() == original
    assert not list(tmp_path.glob("*.ttf"))


def test_cff_embeds_distinct_outlines_across_multiple_pdf_subsets(tmp_path, isolated_fonts):
    _write_cff(isolated_fonts)
    text = "中文⌀Ø∅Φ" + "".join(chr(0x5200 + i) for i in range(300))
    name = engine.choose_pdf_font(require_diameter=True, required_chars=set(text))
    face = pdfmetrics.getFont(name).face
    assert str(isolated_fonts) == str(face.filename)
    assert plots._ensure_cjk_pdf_font() == name
    assert plots._reportlab_cap_scale(name) == pytest.approx(1000 / 700)
    target = tmp_path / "subsets.pdf"
    pdf = Canvas(str(target), pagesize=(2000, 300))
    pdf.setFont(name, 5)
    pdf.drawString(10, 10, text)
    pdf.showPage()
    pdf.setFont(name, 5)
    pdf.drawString(10, 10, "管母⌀25")
    pdf.save()
    page, page2 = PdfReader(target).pages
    assert page.extract_text().strip() == text
    assert page2.extract_text().strip() == "管母⌀25"
    streams = []
    for font in page["/Resources"]["/Font"].values():
        descriptor = font.get_object().get("/FontDescriptor")
        if descriptor:
            streams.append(descriptor.get_object()["/FontFile2"].get_data())
    assert len(streams) >= 2
    ink = set()
    for stream in streams:
        with TTFont(BytesIO(stream)) as embedded:
            assert "glyf" in embedded
            for glyph_name in embedded.getGlyphOrder():
                glyph = embedded["glyf"][glyph_name]
                if glyph.numberOfContours > 0:
                    ink.add(glyph.xMax)
    assert len(ink) >= len(text)


@pytest.mark.parametrize(("fs_type", "missing"), [(2, ""), (256, ""), (512, ""), (0, "⌀"), (0, "母")])
def test_unembeddable_or_incomplete_face_never_satisfies_sld(isolated_fonts, fs_type, missing):
    _write_cff(isolated_fonts, fs_type=fs_type, missing=missing)
    with pytest.raises(ValueError, match="U\\+2300"):
        engine.choose_pdf_font(require_diameter=True, required_chars=set("⌀25管母"))


def test_drawing_directory_alone_cannot_supply_a_pdf_font(isolated_fonts, monkeypatch):
    _write_cff(isolated_fonts)
    monkeypatch.chdir(isolated_fonts.parent)
    monkeypatch.setattr(style_map, "trusted_font_roots", lambda: ())
    with pytest.raises(ValueError, match="U\\+2300"):
        engine.choose_pdf_font(require_diameter=True, required_chars=set("⌀25管母"))


def _native_font(path, missing=""):
    from cad_skill_core.fonts.pdf_unifont import _truetype_program

    source = path.with_suffix(".cff")
    _write_cff(source, missing=missing)
    with TTFont(source) as src:
        path.write_bytes(_truetype_program(src, set(src.getBestCmap()), "CADTestSameName"))


def test_font_rescan_uses_the_actual_face_when_native_versions_share_a_name(tmp_path, monkeypatch):
    font = tmp_path / "native.ttf"
    monkeypatch.setattr(plots, "_SYSTEM_CJK_TTF_CANDIDATES", ((str(font), None),))
    monkeypatch.setattr(plots, "_CACHED_CJK_PDF_FONT_INFO", None)
    first = None
    for missing in ("母", "管"):
        _native_font(font, missing)
        plots._CACHED_CJK_PDF_FONT_INFO = None
        name, supported = plots._ensure_cjk_pdf_font_info()
        assert supported and ord(missing) not in supported
        assert supported == set(pdfmetrics.getFont(name).face.charWidths)
        assert name != first
        first = name


def test_failed_native_registration_tries_the_next_working_face(tmp_path, monkeypatch):
    fonts = [tmp_path / f"face-{i}.ttf" for i in range(2)]
    for path, omitted in zip(fonts, ("管", "母")):
        _native_font(path, omitted)
    monkeypatch.setattr(plots, "_SYSTEM_CJK_TTF_CANDIDATES", tuple((str(p), None) for p in fonts))
    monkeypatch.setattr(plots, "_CACHED_CJK_PDF_FONT_INFO", None)
    register = pdfmetrics.registerFont
    attempted = []

    def refuse_first(font):
        attempted.append(font.face.filename)
        if len(attempted) == 1:
            raise ValueError("native font cannot be registered")
        register(font)

    monkeypatch.setattr(pdfmetrics, "registerFont", refuse_first)
    name, supported = plots._ensure_cjk_pdf_font_info()
    assert len(attempted) == 2
    assert ord("管") in supported and ord("母") not in supported
    assert supported == set(pdfmetrics.getFont(name).face.charWidths)
