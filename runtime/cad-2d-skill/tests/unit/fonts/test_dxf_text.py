"""DXF display text, visible glyphs and the read-only T03 preview path."""

from hashlib import sha256
from pathlib import Path

import ezdxf
from matplotlib.font_manager import findfont
from PIL import Image
from pypdf import PdfReader
import pytest

from cad_skill_core.fonts.style_map import _collect_style_used_chars
from cad_skill_core.revision.common import RevisionError
from cad_skill_core.revision.preview import preview_file, render_regions


def _symbols(version, diameter):
    doc = ezdxf.new(version)
    doc.encoding = "gbk"
    model = doc.modelspace()
    model.add_text(f"{diameter}24 ±0.05 45°", height=4, dxfattribs={"insert": (0, 55)})
    model.add_mtext(r"{\H1.1x;" + diameter + r"36}\P%%p0.1 90%%d",
                    dxfattribs={"insert": (0, 45), "char_height": 4})
    doc.blocks.new("Part").add_text(f"{diameter}8", height=4)
    part = model.add_blockref("Part", (0, 23))
    part.add_attrib("DIA", diameter + "16", (20, 23), dxfattribs={"height": 4})
    # Generate identical line gaps before varying the stored text encoding.
    # ezdxf otherwise sizes that gap from the number of raw escape characters.
    dim = model.add_linear_dim(base=(0, 10), p1=(0, 0), p2=(24, 0), text="⌀24")
    dim.render()
    dim.dimension.dxf.text = diameter + "24"
    doc.blocks.get(dim.dimension.dxf.geometry).query("MTEXT").first.text = diameter + "24"
    return doc


@pytest.mark.parametrize(("diameter", "literal"), [(r"\U+2300", "⌀"), ("%%c", "Ø")])
def test_preview_matches_literal_unicode_in_both_png_and_pdf(tmp_path, diameter, literal):
    font = Path(findfont("DejaVu Sans"))
    outputs = []
    for version, prefix in (("R2000", diameter), ("R2010", literal)):
        src, dst = tmp_path / f"{version}.dxf", tmp_path / version
        _symbols(version, prefix).saveas(src)
        before = src.read_bytes()
        report = preview_file(src, dst, pdf=True, font_map={"Standard": font})
        assert src.read_bytes() == before
        evidence = report["font_evidence"][0]
        assert evidence["backend_exact"] and evidence["glyphs_verified"]
        assert set(evidence["characters"].replace(" ", "")) == set(literal + "123456890±.°")
        with Image.open(dst / report["images"][0]) as image:
            pixels = image.tobytes()
        paths = PdfReader(dst / report["pdf"]).pages[0].get_contents().get_data()
        outputs.append((sha256(pixels).digest(), sha256(paths).digest()))
    assert outputs[0] == outputs[1]


@pytest.mark.parametrize("raw", [r"\U+230024", "⌀24"])
def test_no_ascii_or_slashed_o_pass_for_missing_diameter(tmp_path, raw):
    doc = ezdxf.new("R2000")
    entity = doc.modelspace().add_text(raw, height=4)
    with pytest.raises(RevisionError, match="missing.*⌀"):
        render_regions(doc, [[-1, -1, 40, 10]], tmp_path, "bad",
                       font_map={"Standard": findfont("DejaVu Serif")})
    assert entity.dxf.text == raw
    assert not list(tmp_path.glob("*.png"))


def test_style_coverage_includes_visible_symbols_and_omits_formatting():
    doc = ezdxf.new("R2000")
    msp = doc.modelspace()
    doc.blocks.new("B")
    msp.add_blockref("B", (0, 0)).add_attrib("D", r"\U+230024")
    msp.add_text("%%c36 %%p0.1 90%%D")
    label = msp.add_mtext(r"{\H1.2x;\U+4E2D\U+6587}\P\U+03A6")
    dim = msp.add_linear_dim(base=(0, 8), p1=(0, 0), p2=(24, 0), text=r"\U+2205")
    assert _collect_style_used_chars(doc)["standard"] == set("⌀24Ø36±0.19°中文Φ∅")
    assert label.text.endswith(r"\P\U+03A6")
    assert dim.dimension.dxf.text == r"\U+2205"


@pytest.mark.parametrize(("raw", "visible", "issues"), [
    (r"孔\U+230024 36%%D %%P %%c Ø Φ ∅?", "孔⌀24 36° ± Ø Ø Φ ∅?", ()),
    (r"\U+4e2D\U+6587 \U+D840\U+DC00 \U+03A6", "中文 𠀀 Φ", ()),
    (r"%%%c %%130 %%x", "%c %%130 %%x", ()),
    (r"\\U+230024", r"\\U+230024", ("ambiguous_unicode_escape",)),
    (r"\U+005CU+230024", r"\U+005CU+230024", ("ambiguous_unicode_escape",)),
    (r"\U+23", r"\U+23", ("invalid_unicode_escape",)),
    (r"\U+000A", r"\U+000A", ("invalid_unicode_escape",)),
    (r"\U+D801", r"\U+D801", ("invalid_unicode_escape",)),
    (r"\U+ZZZZ", r"\U+ZZZZ", ("invalid_unicode_escape",)),
    (r"\U+FFFD", "�", ("damaged_text",)),
    ("锟斤拷", "锟斤拷", ("damaged_text",)),
    ("方钢 □20×20", "方钢 □20×20", ()),
    ("管 □ 20", "管 □ 20", ()),
    ("名□□", "名□□", ("ambiguous_square_marker",)),
    ("名称?", "名称?", ()),
    ("编号???", "编号???", ("ambiguous_question_marks",)),
    ("编号？？？", "编号？？？", ("ambiguous_question_marks",)),
])
def test_read_only_display_and_diagnostics(raw, visible, issues):
    from cad_skill_core.fonts.dxf_text import dxf_text_issues, visible_dxf_text

    entity = ezdxf.new().modelspace().add_text(raw)
    assert visible_dxf_text(entity) == visible
    assert dxf_text_issues(entity) == issues
    assert entity.dxf.text == raw


def test_square_section_is_verified_against_the_font_not_rejected_as_damage(tmp_path):
    doc = ezdxf.new("R2000")
    note = doc.modelspace().add_text(r"\U+25A120×20", height=4)
    report = render_regions(doc, [[-1, -1, 40, 10]], tmp_path, "square",
                            font_map={"Standard": findfont("DejaVu Sans")})
    assert report["font_evidence"][0]["characters"] == "□20×"
    assert note.dxf.text == r"\U+25A120×20"


def test_stacked_tolerances_check_glyphs_without_the_stack_delimiter(tmp_path):
    doc = ezdxf.new("R2000")
    doc.modelspace().add_mtext(r"\U+230024{\H0.7x;\S+0.2^ -0.1;}")
    expected = set("⌀24+0.-1")
    assert _collect_style_used_chars(doc)["standard"] == expected
    report = render_regions(doc, [[-1, -10, 40, 10]], tmp_path, "stacked",
                            font_map={"Standard": findfont("DejaVu Sans")})
    assert set(report["font_evidence"][0]["characters"]) == expected


@pytest.mark.parametrize("bad", [r"\U+D801", r"\U+ZZZZ", r"\U+FFFD", "锟斤拷"])
def test_invalid_or_damaged_text_cannot_publish_even_with_ascii_glyphs(tmp_path, bad):
    doc = ezdxf.new("R2000")
    doc.modelspace().add_mtext(bad)
    with pytest.raises(RevisionError, match="damaged_text|invalid_unicode_escape"):
        render_regions(doc, [[0, 0, 40, 10]], tmp_path, "invalid",
                       font_map={"Standard": findfont("DejaVu Sans")})
    assert not list(tmp_path.glob("*.png"))


def test_multiline_attribute_verifies_the_second_line_without_editing_the_source(tmp_path):
    from cad_skill_core.fonts.dxf_text import visible_dxf_text

    doc = ezdxf.new("R2018")
    doc.blocks.new("B")
    attr = doc.modelspace().add_blockref("B", (0, 0)).add_attrib("NOTE", "")
    note = doc.modelspace().add_mtext(r"A\P{\H0.8x;\U+230024}")
    attr.set_mtext(note)
    doc.modelspace().delete_entity(note)
    raw = attr.virtual_mtext_entity().text
    assert visible_dxf_text(attr) == "A\n⌀24"
    assert _collect_style_used_chars(doc)["standard"] == set("A⌀24")
    with pytest.raises(RevisionError, match="missing.*⌀"):
        render_regions(doc, [[-1, -10, 40, 10]], tmp_path, "missing",
                       font_map={"Standard": findfont("DejaVu Serif")})
    report = render_regions(doc, [[-1, -10, 40, 10]], tmp_path, "ok",
                            font_map={"Standard": findfont("DejaVu Sans")})
    assert report["font_evidence"][0]["characters"] == "A⌀24"
    assert attr.virtual_mtext_entity().text == raw
