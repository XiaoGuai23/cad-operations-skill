"""Exercise real local PDF backends. No installed native CAD application is assumed."""
import ezdxf
import pytest
from pypdf import PdfReader

from cad_skill_core.cad_drivers import vector_pdf_delivery as plots


def _pdf_text(path):
    return "".join(PdfReader(path).pages[0].extract_text().split())


@pytest.mark.parametrize("backend", ["primary", "replot"])
def test_preloaded_r12_plot_keeps_unsaved_edits_and_resolves_escapes(tmp_path, backend):
    """Preloaded drawings may still contain code-page escapes and local edits."""
    from hashlib import sha256

    from cad_skill_core.dxf_safety import read_dxf_private

    pdfium = pytest.importorskip("pypdfium2")
    if backend == "replot":
        pytest.importorskip("matplotlib")

    src = tmp_path / "r12.dxf"
    original = ezdxf.new("R12")
    model = original.modelspace()
    model.add_line((0, 0), (185, 70))
    model.add_text(r"NOTE \U+230012 \U+00D8 \U+2205", height=5, dxfattribs={"insert": (10, 45)})
    original.saveas(src)
    raw = src.read_bytes()
    doc = ezdxf.readfile(src)
    text = doc.modelspace().query("TEXT").first
    assert r"\U+230012" in text.dxf.text
    text.dxf.text = edited = text.dxf.text.replace("NOTE", "REV-B")
    control = read_dxf_private(src)
    control.modelspace().query("TEXT").first.dxf.text = "REV-B ⌀12 Ø ∅"
    _, cps = plots._ensure_cjk_pdf_font_info()
    if not cps or not {ord(c) for c in "⌀Ø∅"} <= cps:
        pytest.skip("Need a font with diameter, slashed O and empty set")

    def render(drawing, name):
        dst = tmp_path / name
        if backend == "primary":
            plots.export_dxf_vector_pdf_with_ctb(src, dst, doc=drawing)
            content = _pdf_text(dst)
            expected = "NOTE" if drawing is None else "REV-B"
            assert expected + "⌀12Ø∅" in content and "\\U+" not in content
            assert plots.verify_pdf_ctb_plot_styles(src, dst, doc=drawing)["status"] == "passed"
        else:
            plots._export_dxf_matplotlib_pdf(src, dst, doc=drawing, layout_names=["Model"])
        with pdfium.PdfDocument(str(dst)) as pdf:
            bitmap = pdf[0].render(scale=2, grayscale=True)
            try:
                return bitmap.width, bitmap.height, sha256(bitmap.to_numpy().tobytes()).hexdigest()
            finally:
                bitmap.close()

    reference = render(control, "decoded.pdf")
    result = render(doc, "preloaded.pdf")
    assert result == reference and result != render(None, "file.pdf")
    assert text.dxf.text == edited and doc.dxfversion == "AC1009"
    assert src.read_bytes() == raw


def test_preloaded_hidden_r12_text_uses_the_same_escapes_as_the_plot(tmp_path):
    doc = ezdxf.new("R12")
    doc.layers.add("HIDDEN").off()
    doc.modelspace().add_line((0, 0), (100, 100))
    doc.modelspace().add_text(r"HIDDEN \U+230012", height=4, dxfattribs={"layer": "HIDDEN"})
    source = tmp_path / "hidden.dxf"
    doc.saveas(source)
    expected = plots._collect_layout_plot_expectations(source, ["Model"])
    assert expected[1] == [["HIDDEN ⌀12"]]
    assert plots._collect_layout_plot_expectations(source, ["Model"], doc=doc) == expected
    assert doc.modelspace().query("TEXT").first.dxf.text == r"HIDDEN \U+230012"


def test_independent_plot_preserves_searchable_chinese_and_symbols(tmp_path):
    pytest.importorskip("matplotlib")
    prop, _, ft = plots._resolve_cjk_mpl_font_and_ft2()
    if prop is None:
        pytest.skip("No local Chinese TrueType font")
    doc = ezdxf.new("R2018")
    doc.units = 4
    model = doc.modelspace()
    model.add_lwpolyline([(0, 0), (200, 0), (200, 90), (0, 90)], close=True)
    model.add_text("给水管DN150 ±0.1 30°", height=3.5, dxfattribs={"insert": (12, 60)})
    model.add_mtext("中文 Φ16 Ø20 ⌀25", dxfattribs={"char_height": 3.5, "insert": (12, 28)})
    src, pdf, replot = (tmp_path / name for name in ["source.dxf", "plot.pdf", "independent.pdf"])
    doc.saveas(src)
    meta = plots.export_dxf_vector_pdf_with_ctb(src, pdf)
    plots._export_dxf_matplotlib_pdf(src, replot, pages_meta=meta["pages"])
    for p in (pdf, replot):
        value = _pdf_text(p)
        assert "给水管DN150±0.130°" in value and "中文Φ16" in value
        assert not any(ch in value for ch in "\ufffd□?")
    if all(ft.get_char_index(ord(c)) for c in "Ø⌀"):
        assert "Ø20⌀25" in _pdf_text(replot)
    _, cps = plots._ensure_cjk_pdf_font_info()
    if cps and {ord("Ø"), ord("⌀")} <= cps:
        assert "Ø20⌀25" in _pdf_text(pdf)


@pytest.mark.parametrize(("primary", "secondary", "expected"), [
    ("孔径 Φ20", "孔径 Φ20", "孔径 ⌀20"),
    ("孔径 ⌀20", "孔径 Φ20", "孔径 ⌀20"),
    ("Ø20 ⌀10", "Ø20 ⌀10", "Ø10 ⌀20"),
    ("?? ±0.1", "?? ±0.1", "精度 ±0.1"),
    ("给水管 90°", "给水管 90°", "排水管 90°"),
    ("管水给 90°", "管水给 90°", "给水管 90°"),
    ("中心距 102", "中心距 102", "中心距 120"),
    ("DN105", "DN105", "DN150"),
    ("M12 DN50", "M12 DN50", "M50 DN12"),
    ("10", "10", "100"),
    ("厚度 7 ±0.1 mm", "厚度 7 ±0.1 mm", "厚度 4 ±0.1 mm"),
])
def test_even_identical_pdf_substitutions_do_not_satisfy_source_labels(tmp_path, primary, secondary, expected):
    from reportlab.pdfgen.canvas import Canvas
    from cad_skill_core.cad_drivers.delivery_evidence import compare_pdf_pages_independent

    font, cps = plots._ensure_cjk_pdf_font_info()
    if any(c in primary + secondary and (not cps or ord(c) not in cps) for c in "⌀Ø"):
        pytest.skip("test requires real mixed-diameter glyphs")
    paths = [tmp_path / "one.pdf", tmp_path / "two.pdf"]
    for target, text in zip(paths, (primary, secondary)):
        canvas = Canvas(str(target), pagesize=(360, 240))
        canvas.rect(10, 10, 340, 220)
        canvas.setFont(font, 12)
        canvas.drawString(40, 100, text)
        canvas.save()
    report = compare_pdf_pages_independent(
        *paths, expected_plotted_texts_per_page=[[expected]], cross_engine=True,
    )
    assert report["status"] == "failed"
    assert "PDF_PAGE_SOURCE_TEXT_MISMATCH" in report["pages"][0]["issues"]


def test_separated_measurements_and_reordered_labels_keep_their_values():
    from cad_skill_core.cad_drivers.delivery_evidence import _matches_source_labels

    expected = ["给水管 ⌀ 20   100", "公差 ±0.1 30°"]
    assert _matches_source_labels(expected, "公差 ±0.1 30° 给 水 管 ⌀20 100")
    assert _matches_source_labels(["M12", "DN50", "中心距 120"], "中心距 120 DN50 M12")
    assert not _matches_source_labels(expected, "公差 ±0.1 30° 给水管 ⌀ 21 100")


def test_font_cleanup_never_removes_an_unverified_file(tmp_path, monkeypatch):
    import os
    from cad_skill_core.rendering import pdf_font_cache as cache

    path = tmp_path / "private.ttf"
    path.write_bytes(b"original")
    digest = cache.sha256_file(path)
    cache._release_subset(path, os.getpid() + 1, digest)
    assert path.exists()
    path.write_bytes(b"replacement")
    cache._release_subset(path, os.getpid(), digest)
    assert path.read_bytes() == b"replacement"

    def denied(candidate):
        raise PermissionError("cannot verify file")

    monkeypatch.setattr(cache, "sha256_file", denied)
    cache._release_subset(path, os.getpid(), digest)
    assert path.read_bytes() == b"replacement"


def test_ttc_cache_rechecks_extracted_font_and_rejects_invalid_index(tmp_path, monkeypatch):
    from fontTools.ttLib import TTCollection, TTFont
    from matplotlib.font_manager import findfont

    collection = TTCollection()
    collection.fonts = [TTFont(findfont("DejaVu Sans"))]
    source = tmp_path / "collection.ttc"
    collection.save(source)
    collection.close()
    monkeypatch.setattr(plots, "_EXTRACTED_TTC_TTF_CACHE", {})
    monkeypatch.setattr(plots.tempfile, "tempdir", str(tmp_path))
    assert plots._extract_ttc_subfont_cached_ttf(source, -1) is None
    assert plots._extract_ttc_subfont_cached_ttf(source, 1) is None
    first = plots._extract_ttc_subfont_cached_ttf(source)
    assert first and first.is_file()
    assert plots._extract_ttc_subfont_cached_ttf(source) == first
    raw = first.read_bytes()
    first.write_bytes(b"X" * len(raw))
    fresh = plots._extract_ttc_subfont_cached_ttf(source)
    assert fresh and fresh != first
    assert first.read_bytes() == b"X" * len(raw)
    with TTFont(fresh) as face:
        assert ord("X") in face.getBestCmap()


def test_ttc_extraction_needs_no_cross_volume_rename(tmp_path, monkeypatch):
    from fontTools.ttLib import TTCollection, TTFont
    from matplotlib.font_manager import findfont
    from pathlib import Path

    bundle = TTCollection()
    bundle.fonts = [TTFont(findfont("DejaVu Sans"))]
    source = tmp_path / "collection.ttc"
    bundle.save(source)
    bundle.close()
    monkeypatch.setattr(plots.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(plots, "_EXTRACTED_TTC_TTF_CACHE", {})

    def no_rename(*args):
        raise OSError(650, "temporary volume cannot rename files")

    monkeypatch.setattr(Path, "replace", no_rename)
    result = plots._extract_ttc_subfont_cached_ttf(source, 0)
    assert result and result.parent == tmp_path and result.is_file()


def test_matplotlib_subset_cache_reuses_only_same_glyphs_and_replots_geometry(tmp_path, monkeypatch):
    from matplotlib.backends import _backend_pdf_ps, backend_pdf
    if hasattr(backend_pdf.RendererPdf, "_encode_glyphs"):
        pytest.skip("newer Matplotlib uses its own glyph-subset encoder")
    _, path, face = plots._resolve_cjk_mpl_font_and_ft2()
    if not path or not face or not path.lower().endswith(".ttf") or not face.get_char_index(ord("孔")):
        pytest.skip("requires a local Chinese TTF")
    from cad_skill_core.rendering import pdf_font_cache
    monkeypatch.setattr(pdf_font_cache, "_SUBSETS", {})
    calls = []
    original = _backend_pdf_ps.get_glyphs_subset

    def observe(fontfile, characters):
        calls.append(fontfile)
        return original(fontfile, characters)

    monkeypatch.setattr(_backend_pdf_ps, "get_glyphs_subset", observe)
    outputs = []
    for i, label in enumerate(("孔1", "孔1", "孔2")):
        doc = ezdxf.new("R2018")
        doc.units = 4
        space = doc.modelspace()
        space.add_line((0, 0), (140, 75))
        space.add_line((10, 30), (35 + 20 * i, 30))
        for j in range(120):
            space.add_text(label, height=1.2, dxfattribs={"insert": (j % 10 * 10, 3 + (j // 10) * 4)})
        path_in, path_out = tmp_path / f"in{i}.dxf", tmp_path / f"out{i}.pdf"
        doc.saveas(path_in)
        meta = plots.export_dxf_vector_pdf_with_ctb(path_in, tmp_path / f"ref{i}.pdf")
        plots._export_dxf_matplotlib_pdf(path_in, path_out, pages_meta=meta["pages"])
        assert _pdf_text(path_out).count(label) == 120
        outputs.append(PdfReader(path_out).pages[0].get_contents().get_data())
    assert outputs[0] != outputs[1]
    assert len(pdf_font_cache._SUBSETS) == 2
    assert sum(str(p).casefold() == str(path).casefold() for p in calls) == 2


def _ink_extent_mm(path, window):
    """Measure visible strokes on paper rather than reading the nominal PDF size."""
    pdfium = pytest.importorskip("pypdfium2")
    import numpy as np

    dots_per_mm = 15
    with pdfium.PdfDocument(str(path)) as pdf:
        page = pdf[0]
        bitmap = page.render(scale=dots_per_mm * 25.4 / 72, grayscale=True)
        try:
            pixels = bitmap.to_numpy().reshape(bitmap.height, bitmap.width)
            x0, y0, x1, y1 = [round(v * dots_per_mm) for v in window]
            y, x = np.nonzero(pixels[y0:y1, x0:x1] < 128)
            assert len(x) and min(x.min(), y.min(), x1 - x0 - x.max(), y1 - y0 - y.max()) > 1
            return tuple(float(v) / dots_per_mm for v in (
                x.max() - x.min() + 1, y.max() - y.min() + 1,
                x0 + 0.5 * (x.max() + x.min() + 1), y0 + 0.5 * (y.max() + y.min() + 1),
            ))
        finally:
            bitmap.close()
            page.close()


@pytest.mark.parametrize("with_cjk", [False, True])
@pytest.mark.parametrize("second_backend", [False, True])
def test_nominal_cap_height_center_and_rotation_reach_paper(tmp_path, second_backend, with_cjk):
    if with_cjk and not plots._ensure_cjk_pdf_font_info()[1]:
        pytest.skip("No local TrueType font with Chinese glyphs")
    doc = ezdxf.new("R2018")
    doc.units = 4
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (160, 0), (160, 100), (0, 100)], close=True)
    for angle, y in [(0, 76), (90, 28)]:
        label = msp.add_text("HHHH", height=4.0, dxfattribs={"rotation": angle})
        label.set_placement((80, y), align=ezdxf.enums.TextEntityAlignment.MIDDLE_CENTER)
    if with_cjk:
        msp.add_text("安装板", height=4, dxfattribs={"insert": (5, 50)})
    src, primary, secondary = (tmp_path / n for n in ["cap.dxf", "cap.pdf", "replot.pdf"])
    doc.saveas(src)
    before = src.read_bytes()
    meta = plots.export_dxf_vector_pdf_with_ctb(src, primary)
    if second_backend:
        pytest.importorskip("matplotlib")
        if with_cjk and plots._get_matplotlib_cjk_font_prop() is None:
            pytest.skip("No secondary Chinese font")
        plots._export_dxf_matplotlib_pdf(src, secondary, pages_meta=meta["pages"])
    target = secondary if second_backend else primary
    w, h, cx, cy = _ink_extent_mm(target, (60, 15, 112, 45))
    rw, rh, rx, ry = _ink_extent_mm(target, (71, 53, 101, 103))
    assert (h, rw) == pytest.approx((4, 4), abs=0.15)
    assert w == pytest.approx(rh, abs=0.18)
    assert (cx, cy, rx, ry) == pytest.approx((86, 30, 86, 78), abs=0.2)
    assert src.read_bytes() == before


@pytest.mark.parametrize("rotation", [0, 90])
@pytest.mark.parametrize("engine", ["primary", "secondary", "secondary-cjk"])
def test_text_width_factor_is_horizontal_in_its_own_coordinate_system(tmp_path, rotation, engine):
    doc = ezdxf.new("R2018")
    doc.units = 4
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (140, 0), (140, 80), (0, 80)], close=True)
    for x, factor in ((35, 1.0), (105, 0.65)):
        label = msp.add_text("HHHHH", height=4.0, dxfattribs={"width": factor, "rotation": rotation})
        label.set_placement((x, 40), align=ezdxf.enums.TextEntityAlignment.MIDDLE_CENTER)
    if engine == "secondary-cjk":
        pytest.importorskip("matplotlib")
        if plots._get_matplotlib_cjk_font_prop() is None:
            pytest.skip("No secondary Chinese font")
        msp.add_text("孔距", height=3, dxfattribs={"insert": (66, 70)})
    src, dst = tmp_path / "width.dxf", tmp_path / "width.pdf"
    doc.saveas(src)
    meta = plots.export_dxf_vector_pdf_with_ctb(src, dst)
    if engine != "primary":
        pytest.importorskip("matplotlib")
        dst = tmp_path / "width-replot.pdf"
        plots._export_dxf_matplotlib_pdf(src, dst, pages_meta=meta["pages"])
    assert _pdf_text(dst).count("HHHHH") == 2
    if engine == "secondary-cjk":
        assert "孔距" in _pdf_text(dst)
    left = _ink_extent_mm(dst, (13, 14, 69, 78))
    right = _ink_extent_mm(dst, (83, 14, 139, 78))
    length = 0 if rotation == 0 else 1
    assert right[length] / left[length] == pytest.approx(0.65, abs=0.02)
    assert right[1 - length] == pytest.approx(left[1 - length], abs=0.1)
    assert (left[2], right[2]) == pytest.approx((41, 111), abs=0.2)


@pytest.mark.parametrize("rotation", [0, 90])
def test_model_fit_keeps_wide_labels_inside_the_media_box(tmp_path, rotation):
    doc = ezdxf.new("R2018")
    doc.units = 4
    msp = doc.modelspace()
    msp.add_text("W" * 28, height=4.0, dxfattribs={"width": 1.2, "rotation": rotation})
    src, dst = tmp_path / "fit.dxf", tmp_path / "fit.pdf"
    doc.saveas(src)
    plots.export_dxf_vector_pdf_with_ctb(src, dst)
    media = PdfReader(dst).pages[0].mediabox
    length_mm = float(media.height if rotation else media.width) * 25.4 / 72
    assert length_mm >= 28 * 4 * 1.2 * 1.15 + 12
    assert _pdf_text(dst) == "W" * 28


@pytest.mark.parametrize("rotation", [0, 90])
def test_model_fit_reserves_both_renderers_with_cid_fallback(tmp_path, monkeypatch, rotation):
    # A CID font may have a narrower W than the independent PDF core font.
    monkeypatch.setattr(plots, "_SYSTEM_CJK_TTF_CANDIDATES", ())
    monkeypatch.setattr(plots, "_CACHED_CJK_PDF_FONT_INFO", None)
    doc = ezdxf.new("R2018")
    doc.units = 4
    value = "W" * 28
    doc.modelspace().add_text(value, height=4, dxfattribs={"rotation": rotation, "width": 1.2})
    source, target = tmp_path / "wide.dxf", tmp_path / "wide.pdf"
    doc.saveas(source)
    plots.export_dxf_vector_pdf_with_ctb(source, target)
    assert plots._ensure_cjk_pdf_font() == "STSong-Light"
    media = PdfReader(target).pages[0].mediabox
    length_mm = float(media.height if rotation else media.width) * 25.4 / 72
    # Helvetica.afm has a 718 unit cap height and 944 units of advance for W.
    assert length_mm >= len(value) * 4 * 1.2 * 944 / 718 + 12 - 0.001
    assert _pdf_text(target) == value


def test_expanding_model_text_never_resizes_fixed_paper():
    doc = ezdxf.new("R2018")
    bounds = (0.0, 0.0, 297.0, 210.0)
    scene = {"paper_setup": {}, "bounds_mm": bounds,
             "primitives": [{"k": "text", "x": 290, "y": 170, "s": 5, "t": "W" * 50}]}
    assert plots._plot_bounds(scene, doc, "Helvetica") == bounds


def test_ascii_advance_uses_pdf_font_metrics_with_kerning(monkeypatch):
    # Model the AFM API shared by the old and new Matplotlib backends.
    metrics = plots._mpl_core_metrics()

    class CoreMetrics:
        get_str_bbox_and_descent = staticmethod(metrics.get_str_bbox_and_descent)

    monkeypatch.setattr(plots, "_mpl_core_metrics", CoreMetrics)
    assert plots._measure_cached_ttf_width_pt("", 12, use_cjk=False) == 0
    for text in ("AV", "To", "W 1", "HHHH"):
        expected = metrics.get_str_bbox_and_descent(text)[2] * 12 / 1000
        assert plots._measure_cached_ttf_width_pt(text, 12, use_cjk=False) == pytest.approx(expected)


@pytest.mark.parametrize("second_backend", [False, True])
def test_mtext_spacing_respects_the_cap_height_and_does_not_stretch_to_box_width(tmp_path, second_backend):
    doc = ezdxf.new("R2018")
    doc.units = 4
    model = doc.modelspace()
    model.add_lwpolyline([(0, 0), (160, 0), (160, 100), (0, 100)], close=True)
    for x, width, factor in [(40, 30, 1.0), (120, 50, 1.5)]:
        model.add_mtext(r"HHHH\PHHHH", dxfattribs={
            "insert": (x, 40), "width": width, "char_height": 4.0, "attachment_point": 5,
            "line_spacing_factor": factor, "line_spacing_style": 2,
        })
    src, dst = tmp_path / "note.dxf", tmp_path / "note.pdf"
    doc.saveas(src)
    meta = plots.export_dxf_vector_pdf_with_ctb(src, dst)
    if second_backend:
        pytest.importorskip("matplotlib")
        dst = tmp_path / "note-second.pdf"
        plots._export_dxf_matplotlib_pdf(src, dst, pages_meta=meta["pages"])
    assert _pdf_text(dst) == "HHHH" * 4
    left = _ink_extent_mm(dst, (20, 49, 72, 84))
    right = _ink_extent_mm(dst, (100, 49, 152, 84))
    assert left[0] == pytest.approx(right[0], abs=0.1)
    assert (left[1], right[1]) == pytest.approx((4 + 20 / 3, 4 + 10), abs=0.16)
    assert (left[2], left[3], right[2], right[3]) == pytest.approx((46, 66, 126, 66), abs=0.2)


@pytest.mark.parametrize("entity_type", ["TEXT", "MTEXT", "ATTRIB"])
def test_outline_replot_paints_each_symbol_when_the_declared_font_lacks_it(tmp_path, entity_type):
    from pathlib import Path
    from cad_skill_core.fonts.style_map import _font_covers_text, build_auto_style_font_map_for_doc

    doc = ezdxf.new("R2018")
    doc.units = 4
    style = doc.styles.add("NOTES", font="simsun.ttc")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (120, 0), (120, 60), (0, 60)], close=True)
    # An INSERT in Model triggers the full drawing frontend, bypassing batch text.
    blk = doc.blocks.new("MARK")
    blk.add_line((1, 1), (3, 1))
    ref = msp.add_blockref("MARK", (0, 0))
    for i, char in enumerate("⌀∅²"):
        pos = (20 + i * 40, 30)
        if entity_type == "TEXT":
            blk.add_text(char, height=6, dxfattribs={"insert": pos, "style": "NOTES"})
        elif entity_type == "MTEXT":
            msp.add_mtext(char, dxfattribs={"insert": pos, "char_height": 6, "style": "NOTES"})
        else:
            ref.add_attrib(f"SYMBOL{i}", char, pos, dxfattribs={"height": 6, "style": "NOTES"})
    f = Path(build_auto_style_font_map_for_doc(doc)["notes"])
    if not _font_covers_text(f, set("⌀∅²")):
        pytest.skip("Requires one local font with all three engineering symbols")
    src, out = tmp_path / "declared.dxf", tmp_path / "replot.pdf"
    doc.saveas(src)
    before = src.read_bytes()
    result = plots._export_dxf_matplotlib_pdf(src, out, layout_names=["Model"], doc=doc)
    for x in (26, 66, 106):
        w, h, _, _ = _ink_extent_mm(out, (x - 5, 21, x + 16, 51))
        assert w > 1.0 and h > 1.0
    if f.name.casefold() != "simsun.ttc":
        assert any(row["style"] == "NOTES" and row["selected"].casefold() == f.name.casefold()
                   for row in result["outline_font_replacements"])
    assert src.read_bytes() == before and style.dxf.font == "simsun.ttc"


@pytest.mark.parametrize("use_block", [False, True])
def test_outline_replot_refuses_a_visible_missing_glyph_without_publishing(tmp_path, monkeypatch, use_block):
    from cad_skill_core.fonts import style_map
    from ezdxf.addons.drawing import RenderContext
    from ezdxf.addons.drawing.unified_text_renderer import UnifiedTextRenderer

    doc = ezdxf.new("R2018")
    doc.units = 4
    doc.styles.add("LABEL", font="DejaVuSans.ttf")
    if use_block:
        doc.blocks.new("MARK").add_line((0, 0), (120, 80))
        doc.modelspace().add_blockref("MARK", (0, 0))
    else:
        doc.modelspace().add_line((0, 0), (120, 80))
    # Font managers can substitute a complete local face even for a nominally
    # Latin font. Find a real printable character absent from the resolved face.
    face = RenderContext(doc, export_mode=True).fonts["label"]
    font = UnifiedTextRenderer().get_font(face)
    cmap = font.glyph_cache.cmap
    ft = plots._resolve_cjk_mpl_font_and_ft2()[2]
    cp = next(i for i in range(0x20000, 0x2A6DF) if i not in cmap and (ft is None or not ft.get_char_index(i)))
    doc.layers.add("HIDDEN")
    doc.modelspace().add_text(chr(cp), height=3,
                              dxfattribs={"style": "LABEL", "insert": (30, 30), "layer": "HIDDEN"})
    src, out = tmp_path / "missing.dxf", tmp_path / "preview.pdf"
    doc.saveas(src)
    monkeypatch.setattr(style_map, "verified_style_replacements", lambda *a, **kw: {}, raising=False)
    with pytest.raises(ValueError, match=rf"U\+{cp:04X}"):
        plots._export_dxf_matplotlib_pdf(src, out, layout_names=["Model"])
    assert not out.exists()
    plots._export_dxf_matplotlib_pdf(src, out, layout_names=["Model"], extra_non_plottable_layers=["HIDDEN"])
    assert out.is_file() and ezdxf.readfile(src).layers.get("HIDDEN").is_on()


@pytest.mark.parametrize("error", [RuntimeError, OSError])
def test_glyph_lookup_failure_replots_the_whole_page_with_both_labels(tmp_path, monkeypatch, error):
    """The fallback must paint both labels, even when PDF text becomes outlines."""
    from cad_skill_core.fonts.style_map import _font_covers_text, build_auto_style_font_map_for_doc
    from pathlib import Path

    if plots._get_matplotlib_cjk_font_prop() is None:
        pytest.skip("No local Chinese font for the batch renderer")
    doc = ezdxf.new("R2010")
    doc.units = 4
    model = doc.modelspace()
    model.add_lwpolyline([(0, 0), (200, 0), (200, 100), (0, 100)], close=True)
    for label, y in [("正常标注A", 30), ("触发异常爆点", 60)]:
        model.add_text(label, height=4, dxfattribs={"insert": (20, y)})
    available = Path(build_auto_style_font_map_for_doc(doc)["standard"])
    if not _font_covers_text(available, set("正常标注A触发异常爆点")):
        pytest.skip("No complete font for the independent outline renderer")
    src, dst = tmp_path / "lookup.dxf", tmp_path / "lookup.pdf"
    doc.saveas(src)
    before = src.read_bytes()
    attempts = []

    class FaultyFace:
        def get_char_index(self, cp):
            if cp == ord("爆"):
                attempts.append(cp)
                raise error("glyph index unavailable")
            return 1

    monkeypatch.setattr(plots, "_CACHED_MPL_CJK_FT2FONT", FaultyFace())
    result = plots._export_dxf_matplotlib_pdf(src, dst, layout_names=["Model"])
    assert attempts and result["page_count"] == 1 and src.read_bytes() == before
    for top in (35, 65):
        w, h, *_ = _ink_extent_mm(dst, (19, top, 96, top + 20))
        assert w > 12 and h > 2
    operators = [name for _, name in PdfReader(dst).pages[0].get_contents().operations]
    assert operators.count(b"BT") == operators.count(b"ET")


def test_independent_native_diameter_uses_exact_installed_font_despite_stale_backend_cache(tmp_path, monkeypatch):
    """A verified local font is not proof that the independent renderer selected it."""
    import shutil
    from ezdxf.fonts import fonts
    from ezdxf.fonts.font_manager import get_ttf_font_face
    from matplotlib.font_manager import findfont
    from cad_skill_core.fonts import style_map

    declared, cached = tmp_path / "installed", tmp_path / "old-cache"
    declared.mkdir()
    cached.mkdir()
    good, bad = declared / "Engineering.ttf", cached / "Engineering.ttf"
    shutil.copyfile(findfont("DejaVu Sans"), good)
    shutil.copyfile(findfont("DejaVu Serif"), bad)
    assert style_map._font_covers_text(good, set("⌀20Ø"))
    assert not style_map._font_covers_text(bad, {"⌀"})
    monkeypatch.setattr(style_map, "trusted_font_roots", lambda: (declared,))
    manager = fonts.font_manager
    monkeypatch.setattr(manager._font_cache, "_cache", dict(manager._font_cache._cache))
    monkeypatch.setattr(manager, "_loaded_ttf_fonts", dict(manager._loaded_ttf_fonts))
    monkeypatch.setattr(fonts.TrueTypeFont, "_glyph_caches", dict(fonts.TrueTypeFont._glyph_caches))
    manager._font_cache.add_entry(bad, get_ttf_font_face(bad))
    stale = fonts.make_font(bad.name, 1.0)
    assert stale.glyph_cache.cmap.get(0x2300) is None

    doc = ezdxf.new("R2018")
    doc.units = 4
    doc.styles.new("DIM", dxfattribs={"font": good.name})
    doc.dimstyles.new("ENG", dxfattribs={"dimtxsty": "DIM", "dimtxt": 3})
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (100, 0), (100, 60), (0, 60)], close=True)
    msp.add_circle((50, 30), 10)
    dim = msp.add_diameter_dim(center=(50, 30), radius=10, angle=45,
                               dimstyle="ENG", text="⌀20")
    dim.render()
    assert style_map.inspect_glyph_coverage(doc)["findings"] == []
    assert not style_map.verified_style_replacements(doc)
    source, output = tmp_path / "plate.dxf", tmp_path / "replot.pdf"
    doc.saveas(source)
    original = source.read_bytes()

    result = plots._export_dxf_matplotlib_pdf(source, output, layout_names=["Model"])
    assert output.is_file() and result["page_count"] == 1
    assert any(row["style"] == "DIM" and row["selected"] == good.name
               for row in result["outline_font_replacements"])
    assert source.read_bytes() == original and doc.styles.get("DIM").dxf.font == good.name
    assert manager._font_cache.get(good.name, "").file_path == bad
    assert fonts.TrueTypeFont._glyph_caches[good.name.casefold()] is stale.glyph_cache
