"""Only short, ordinary, balanced PDF text constructs use the fast exit."""
import pytest

from cad_skill_core.cad_drivers.delivery_evidence import _find_matching_top_level_et


@pytest.mark.parametrize("body", [
    b"/F1 12 Tf (parcel 1) Tj",
    b"/F1 12 Tf (road\\(3\\)X) Tj",
    b"/F2 8.5 Tf (a\\053b) Tj\n2 Tc [(TEXT) (b)] TJ",
    b"(a ET b) Tj",
    b"(a (nested ET body) b) Tj",
    b"(new\\\nline ET text) Tj",
    b"(%abc ET def) Tj",
    b"% ET and BI and Do\n(name) Tj",
    b"/ET 12 Tf (abc) Tj",
    b"(BI) Tj (Do) Tj",
    b"<4554> Tj",
    b"ETname (abc) Tj",
])
def test_text_end_is_a_top_level_operator(body):
    prefix = b"q BT " + body + b"\t"
    assert _find_matching_top_level_et(prefix + b"ET\nQ", 4) == len(prefix)


@pytest.mark.parametrize("body", [
    b" (unterminated ET ",
    b" <0000 ET ",
    b" /F2 8 Tf /X0 Do ET ",
    b" BI /W 1 /H 1 ET ",
    b" () Tj /ET ",
    b" % ET ",
])
def test_unsupported_or_unclosed_text_has_no_valid_exit(body):
    assert _find_matching_top_level_et(b"BT" + body, 2) == -1
