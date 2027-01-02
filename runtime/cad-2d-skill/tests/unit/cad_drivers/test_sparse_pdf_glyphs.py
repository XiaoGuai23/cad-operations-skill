"""Static TrueType outline preservation and permission handling."""

import io

import pytest


@pytest.fixture()
def font_path(tmp_path):
    pytest.importorskip("matplotlib")
    from fontTools.fontBuilder import FontBuilder
    from fontTools.pens.ttGlyphPen import TTGlyphPen

    # Construct our own program, including a nested translated composite and
    # a long run of identical advances (short hmtx bearing entries).
    fb = FontBuilder(1000)
    names = [".notdef"] + [f"g{i}" for i in range(1, 4100)]
    fb.setupGlyphOrder(names)
    fb.setupCharacterMap({ord("A"): "g5", ord("轮"): "g4099", ord("轴"): "g410"})
    empty = TTGlyphPen(None).glyph()
    shapes = dict.fromkeys(names, empty)
    for name, width in (("g5", 150), ("g410", 275)):
        pen = TTGlyphPen(None)
        pen.moveTo((25, 0))
        pen.lineTo((25, 800))
        pen.lineTo((width, 800))
        pen.lineTo((width, 0))
        pen.closePath()
        shapes[name] = pen.glyph()
    for label, source in (("g333", "g5"), ("g4099", "g333")):
        pen = TTGlyphPen(shapes)
        pen.addComponent(source, (1, 0, 0, 1, 0, 0))
        pen.addComponent("g410", (1, 0, 0, 1, 320, 0))
        shapes[label] = pen.glyph()
    fb.setupGlyf(shapes)
    metrics = dict.fromkeys(names, (700, 25))
    metrics["g5"] = (195, 25)
    fb.setupHorizontalMetrics(metrics)
    fb.setupHorizontalHeader(ascent=800, descent=-200)
    fb.setupNameTable({"familyName": "Plot Test", "styleName": "Regular", "psName": "Plot-Test"})
    fb.setupOS2(sTypoAscender=800, sTypoDescender=-200, usWinAscent=800, usWinDescent=200, fsType=0)
    fb.setupPost(keepGlyphNames=False)
    path = tmp_path / "synthetic.ttf"
    fb.save(path)
    return path


def test_sparse_subset_preserves_advances_bearings_and_nested_composites(font_path):
    import numpy as np
    from fontTools.ttLib import TTFont
    from matplotlib.ft2font import FT2Font
    from cad_skill_core.rendering.pdf_font_cache import _sparse_truetype

    face = FT2Font(str(font_path))
    data = _sparse_truetype(face, "A轮")
    assert data and len(data) < font_path.stat().st_size
    with TTFont(io.BytesIO(data)) as subset:
        assert subset["maxp"].numGlyphs == 8  # first 4, A, two composite levels and their component
    reduced = FT2Font(io.BytesIO(data))
    assert reduced.get_char_index(ord("轴")) == 0
    for char in "A轮":
        original = face.load_char(ord(char))
        compact = reduced.load_char(ord(char))
        assert original.horiAdvance == compact.horiAdvance
        assert original.horiBearingX == compact.horiBearingX
        for path, other in zip(face.get_path(), reduced.get_path(), strict=True):
            np.testing.assert_array_equal(path, other)


@pytest.mark.parametrize("flags", [2, 0x100, 0x200])
def test_private_subset_respects_embedding_restrictions(font_path, flags, monkeypatch):
    from fontTools.ttLib import TTFont
    from matplotlib.ft2font import FT2Font
    from cad_skill_core.rendering import pdf_font_cache

    restricted = font_path.with_name("restricted.ttf")
    with TTFont(font_path) as font:
        font["OS/2"].fsType = flags
        font.save(restricted)
    face = FT2Font(str(restricted))
    with pytest.raises(PermissionError):
        pdf_font_cache._sparse_truetype(face, "A轮")
    monkeypatch.setattr(pdf_font_cache, "_SUBSETS", {})
    assert pdf_font_cache.subset_for_batch(face, "A轮") is face
    assert not pdf_font_cache._SUBSETS


def test_verified_font_changed_during_plot_is_not_published(font_path, monkeypatch):
    from matplotlib.ft2font import FT2Font
    from cad_skill_core.rendering import pdf_font_cache

    monkeypatch.setattr(pdf_font_cache, "_SUBSETS", {})
    face = FT2Font(str(font_path))
    stale = (font_path, "0" * 64)
    assert pdf_font_cache.subset_for_batch(face, "A轮", verified_font=stale) is face
    assert not pdf_font_cache._SUBSETS


@pytest.fixture()
def replaced_font(font_path):
    from hashlib import sha256
    from fontTools.ttLib import TTFont
    from matplotlib.ft2font import FT2Font

    # Use a detached face so the fixture also works where Windows locks open files.
    old = FT2Font(io.BytesIO(font_path.read_bytes()))
    with TTFont(io.BytesIO(font_path.read_bytes())) as font:
        previous = font.getBestCmap().copy()
        for table in font["cmap"].tables:
            table.cmap[ord("A")] = previous[ord("轴")]
            table.cmap[ord("轴")] = previous[ord("A")]
        font.save(font_path)
    current = FT2Font(str(font_path))
    assert current.num_glyphs == old.num_glyphs
    assert current.get_char_index(ord("A")) != old.get_char_index(ord("A"))
    return old, current, (font_path, sha256(font_path.read_bytes()).hexdigest())


def test_cached_face_cannot_supply_old_glyph_indices_for_updated_font(replaced_font, monkeypatch):
    from types import SimpleNamespace
    from cad_skill_core.rendering import pdf_font_cache

    old, current, bound = replaced_font
    stale = SimpleNamespace(fname=str(bound[0]), num_glyphs=old.num_glyphs, get_char_index=old.get_char_index)
    monkeypatch.setattr(pdf_font_cache, "_SUBSETS", {})
    result = pdf_font_cache.subset_for_batch(stale, "A轴", verified_font=bound)
    for c in "A轴":
        assert result.load_char(ord(c)).horiAdvance == current.load_char(ord(c)).horiAdvance


def test_verified_replot_aligns_with_replaced_font_metrics(replaced_font, monkeypatch):
    import ezdxf
    from ezdxf.enums import TextEntityAlignment
    from matplotlib.figure import Figure
    from matplotlib.font_manager import FontProperties
    from cad_skill_core.cad_drivers import vector_pdf_delivery as plots

    old, current, bound = replaced_font
    monkeypatch.setattr(plots, "_CACHED_MPL_CJK_TTF_PROP", FontProperties(fname=str(bound[0])))
    monkeypatch.setattr(plots, "_CACHED_MPL_CJK_FT2FONT", old)
    monkeypatch.setattr(plots, "_CACHED_MPL_CJK_ADVANCE_EM", {})
    doc = ezdxf.new()
    layout = doc.modelspace()
    layout.add_text("轴", height=4).set_placement((10, 30), align=TextEntityAlignment.RIGHT)
    axes = Figure().subplots()
    assert plots._try_fast_matplotlib_line_collection(doc, layout, axes, verified_font=bound)
    record, = axes.artists[0]._recs
    current.set_size(100, 72)
    width = current.load_char(ord("轴")).linearHoriAdvance / (65536 * 100)
    assert record[5] == pytest.approx(-width * record[3])


def test_direct_export_keeps_backend_subsetter_after_private_plot(replaced_font, monkeypatch):
    from matplotlib.backends import _backend_pdf_ps
    from cad_skill_core.rendering import pdf_font_cache

    _, current, bound = replaced_font
    monkeypatch.setattr(pdf_font_cache, "_SUBSETS", {})
    normal = _backend_pdf_ps.get_glyphs_subset
    calls = []

    def observe(*args, **kwargs):
        calls.append(args)
        return normal(*args, **kwargs)

    monkeypatch.setattr(_backend_pdf_ps, "get_glyphs_subset", observe)
    assert pdf_font_cache.subset_for_batch(current, "A轴", verified_font=bound) is not current
    assert not calls
    assert pdf_font_cache.subset_for_batch(current, "A轴") is not current
    assert len(calls) == 1


def test_direct_subset_uses_current_file_for_a_single_remapped_glyph(replaced_font, monkeypatch):
    from types import SimpleNamespace
    import numpy as np
    from cad_skill_core.rendering import pdf_font_cache

    old, current, bound = replaced_font
    stale = SimpleNamespace(fname=str(bound[0]), num_glyphs=old.num_glyphs, get_char_index=old.get_char_index)
    monkeypatch.setattr(pdf_font_cache, "_SUBSETS", {})
    # Asking for both swapped letters would give the same set of indices.
    compact = pdf_font_cache.subset_for_batch(stale, "A")
    assert compact is not stale
    assert compact.get_char_index(ord("A"))
    assert not compact.get_char_index(ord("轴"))
    assert not compact.get_char_index(ord("轮"))
    assert compact.load_char(ord("A")).horiAdvance == current.load_char(ord("A")).horiAdvance
    for path, expected in zip(compact.get_path(), current.get_path(), strict=True):
        np.testing.assert_array_equal(path, expected)


@pytest.mark.parametrize("attribute, value", [("face_index", 1), ("num_faces", 2)])
def test_subsets_do_not_mix_collection_faces(font_path, attribute, value, monkeypatch):
    from types import SimpleNamespace
    from cad_skill_core.rendering import pdf_font_cache

    face = SimpleNamespace(fname=str(font_path), **{attribute: value})
    monkeypatch.setattr(pdf_font_cache, "_SUBSETS", {})
    assert pdf_font_cache.subset_for_batch(face, "A") is face
    assert not pdf_font_cache._SUBSETS


def test_extended_glyph_table_is_not_decoded_as_traditional_truetype(font_path, monkeypatch):
    from fontTools.ttLib import TTFont
    from matplotlib.ft2font import FT2Font
    from cad_skill_core.rendering import pdf_font_cache

    # A font can expose both tables. The compact reader only knows the
    # lowercase glyf/loca pair with 16-bit component references.
    original = TTFont.__contains__
    monkeypatch.setattr(TTFont, "__contains__", lambda self, tag: tag == "GLYF" or original(self, tag))
    assert pdf_font_cache._sparse_truetype(FT2Font(str(font_path)), "A轮") is None


@pytest.mark.parametrize("verified", [False, True])
def test_missing_character_does_not_publish_partial_subset(font_path, monkeypatch, verified):
    from hashlib import sha256
    from matplotlib.ft2font import FT2Font
    from cad_skill_core.rendering import pdf_font_cache

    face = FT2Font(str(font_path))
    assert face.get_char_index(ord("齿")) == 0
    bound = (font_path, sha256(font_path.read_bytes()).hexdigest()) if verified else None
    monkeypatch.setattr(pdf_font_cache, "_SUBSETS", {})
    assert pdf_font_cache.subset_for_batch(face, "A齿", verified_font=bound) is face
    assert not pdf_font_cache._SUBSETS
