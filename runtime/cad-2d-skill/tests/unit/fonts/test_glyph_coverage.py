"""Opt-in coverage evidence for actual DXF labels, independent of preview fallback."""

from pathlib import Path

import ezdxf
from matplotlib.font_manager import findfont
import pytest

from cad_skill_core.fonts import style_map


def test_coverage_follows_blocks_and_checks_decoded_glyphs_without_mutation():
    doc = ezdxf.new("R2000")
    font = Path(findfont("DejaVu Serif"))
    doc.styles.add("Part", font=font.name)
    unused = doc.blocks.new("Unused")
    unused.add_text("中文")
    block = doc.blocks.new("Symbol")
    block.add_mtext(r"{\H0.8x;%%c36}\P90%%d", dxfattribs={"style": "Part"})
    insert = doc.modelspace().add_blockref("Symbol", (0, 0))
    attr = insert.add_attrib("DIA", r"\U+230024", dxfattribs={"style": "Part"})
    before = attr.dxf.text
    result = style_map.inspect_glyph_coverage(doc)
    assert result["pending"] == []
    issue, = result["findings"]
    assert issue["code"] == "missing_glyphs" and issue["style"] == "Part"
    assert issue["source_font"] == font.name
    assert issue["missing_characters"] == "⌀" and issue["missing_codepoints"] == ["U+2300"]
    row, = result["observations"]
    assert set(row["characters"]) == set("24⌀Ø3690°")
    assert attr.dxf.text == before and doc.styles.get("Part").dxf.font == font.name


def test_trusted_font_with_coverage_passes_on_paper_and_dimension_geometry():
    doc = ezdxf.new("R2010")
    doc.styles.get("Standard").dxf.font = Path(findfont("DejaVu Sans")).name
    doc.layout().add_text("Φ Ø ∅")
    dim = doc.modelspace().add_linear_dim(base=(0, 8), p1=(0, 0), p2=(24, 0), text=r"\U+230024")
    dim.render()
    report = style_map.inspect_glyph_coverage(doc)
    assert not report["findings"] and not report["pending"]
    item, = report["observations"]
    assert item["status"] == "covered" and set(item["characters"]) == set("ΦØ∅⌀24")


@pytest.mark.parametrize(("source", "reason"), [
    ("missing_example_p0.ttf", "font_unavailable"),
    ("gbenor.shx", "shx_glyphs_unverified"),
    ("gbenor", "shx_glyphs_unverified"),
    (r"\\example.invalid\share\DejaVuSans.ttf", "font_substitution_required"),
])
def test_original_font_not_proven_by_fallback_or_untrusted_paths(monkeypatch, source, reason):
    doc = ezdxf.new()
    doc.styles.add("CN", font=source)
    doc.modelspace().add_text("ABC", dxfattribs={"style": "CN"})
    original = Path.resolve

    def safe_resolve(path, *args, **kwargs):
        assert "example.invalid" not in str(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", safe_resolve)
    result = style_map.inspect_glyph_coverage(doc)
    assert result["findings"] == []
    pending, = result["pending"]
    assert pending["code"] == reason and pending["source_font"] == source
    assert doc.styles.get("CN").dxf.font == source


def test_inline_override_is_not_misreported_as_a_base_font_failure():
    doc = ezdxf.new()
    doc.styles.get("Standard").dxf.font = Path(findfont("DejaVu Serif")).name
    doc.modelspace().add_mtext(r"A {\fMissing Example Family;\U+230024}")
    report = style_map.inspect_glyph_coverage(doc)
    assert report["findings"] == []
    item, = report["pending"]
    assert item["code"] == "inline_font_unverified"
