"""Feature reuse must not imply a reused PDF comparison decision."""

from collections import OrderedDict
import os

import pytest
from reportlab.pdfgen.canvas import Canvas

from cad_skill_core.cad_drivers import delivery_evidence as evidence


@pytest.fixture(autouse=True)
def _empty_features(monkeypatch):
    monkeypatch.setattr(evidence, "_PAGE_FEATURES", OrderedDict())


def _pdf(path, *, width=500, label="DN105"):
    canvas = Canvas(str(path), pagesize=(width, 360), pageCompression=0, invariant=1)
    canvas.rect(30, 30, width - 60, 300)
    canvas.drawString(100, 180, label)
    canvas.save()
    return path


def test_reuse_rechecks_source_size_and_hidden_text_and_isolates_reports(tmp_path, monkeypatch):
    a = _pdf(tmp_path / "a.pdf")
    b = _pdf(tmp_path / "b.pdf")
    compare = evidence.compare_pdf_pages_independent
    original = evidence._extract_page_signature
    calls = []

    def count(*args, **kwargs):
        calls.append(kwargs["fast_cross_engine"])
        return original(*args, **kwargs)

    monkeypatch.setattr(evidence, "_extract_page_signature", count)
    report = compare(a, b, cross_engine=True, expected_plotted_texts_per_page=[["DN105"]])
    assert report["status"] == "passed"
    assert calls == [True]
    report["pages"][0]["delivered_path_bbox_pt"][0] = -500
    if report["raster_engine_used"]:
        report["pages"][0]["raster_check"]["shape_match"] = False
    changed = compare(a, b, cross_engine=True, expected_plotted_texts_per_page=[["DN150"]],
                      expected_page_sizes_mm=[(300, 900)], forbidden_texts_per_page=[["DN105"]])
    assert calls == [True]
    assert changed["status"] == "failed"
    page = changed["pages"][0]
    assert page["delivered_path_bbox_pt"][0] == 30
    assert {"PDF_PAGE_SOURCE_TEXT_MISMATCH", "PDF_HIDDEN_LAYER_TEXT_PLOTTED",
            "PDF_LAYOUT_PAPER_SIZE_MISMATCH"} <= set(page["issues"])
    if changed["raster_engine_used"]:
        assert page["raster_check"]["shape_match"] is True
    assert compare(a, b)["status"] == "passed"
    assert calls == [True, False]


def test_valid_header_cannot_authorize_different_snapshot_bytes(tmp_path, monkeypatch):
    a = _pdf(tmp_path / "a.pdf")
    b = _pdf(tmp_path / "b.pdf")
    read = evidence._PdfSnapshot.read

    def swap(path):
        if path == b:
            path.write_bytes(b"!" + path.read_bytes()[1:])
        return read(path)

    monkeypatch.setattr(evidence._PdfSnapshot, "read", staticmethod(swap))
    report = evidence.compare_pdf_pages_independent(a, b)
    assert report["status"] == "failed" and report["code"] == "INVALID_PDF_HEADER"
    assert "replot_pdf" in report["message"] and not evidence._PAGE_FEATURES


def test_same_size_and_timestamp_replacement_does_not_match(tmp_path):
    a = _pdf(tmp_path / "a.pdf")
    b = _pdf(tmp_path / "b.pdf")
    first = evidence.compare_pdf_pages_independent(a, b)
    stat = b.stat()
    b.write_bytes(b.read_bytes().replace(b"DN105", b"DN150"))
    os.utime(b, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert b.stat().st_size == stat.st_size
    report = evidence.compare_pdf_pages_independent(a, b)
    assert report["replot_pdf_sha256"] != first["replot_pdf_sha256"]
    assert report["status"] == "failed"
    assert "PDF_PAGE_TEXT_MISMATCH" in report["pages"][0]["issues"]


def test_mid_comparison_change_fails_even_when_features_are_cached(tmp_path, monkeypatch):
    a = _pdf(tmp_path / "a.pdf")
    b = _pdf(tmp_path / "b.pdf")
    assert evidence.compare_pdf_pages_independent(a, b)["status"] == "passed"
    original = evidence._comparison_page_features

    def replace(*args, **kwargs):
        result = original(*args, **kwargs)
        b.write_bytes(b.read_bytes().replace(b"DN105", b"DN150"))
        return result

    monkeypatch.setattr(evidence, "_comparison_page_features", replace)
    with pytest.raises(ValueError, match="changed"):
        evidence.compare_pdf_pages_independent(a, b)


def test_replot_uses_current_delivery_scale_and_recomputes_pixel_difference(tmp_path, monkeypatch):
    a = _pdf(tmp_path / "a.pdf", width=1250)
    b = _pdf(tmp_path / "b.pdf", width=500)
    first = evidence.compare_pdf_pages_independent(b, b)
    assert first["status"] == "passed"
    paired = evidence.compare_pdf_pages_independent(a, b)
    assert paired["status"] == "failed"
    if first["raster_engine_used"]:
        scales = {key[-1] for key in evidence._PAGE_FEATURES if key[0] == "pixels" and key[-1] is not None}
        assert len(scales) == 2
        assert not paired["pages"][0]["raster_check"]["shape_match"]
    monkeypatch.setattr(evidence, "_PAGE_FEATURES", OrderedDict())
    assert paired == evidence.compare_pdf_pages_independent(a, b)


def test_feature_cache_respects_both_bounds():
    for i in range(evidence._PAGE_FEATURE_LIMIT + 2):
        evidence._remember_page_feature((i,), b"small")
    assert len(evidence._PAGE_FEATURES) == evidence._PAGE_FEATURE_LIMIT
    assert evidence._page_feature((0,)) is None
    evidence._remember_page_feature(("big",), b"x" * (evidence._PAGE_FEATURE_BYTES + 1))
    assert evidence._page_feature(("big",)) is None


def test_large_mixed_state_and_paint_ops_match_scalar_scanner():
    raw = (
        b"1 0 0 1 0 0 cm 0 0 0 RG 1.2 w 1 J [1 2] 0 d 0 j\n"
        + b"q 0 0 m 10.5 -20.25 l 12 40 l h S Q\n" * 600
        + b"n 0 0 m 1 2 l b* n 0 0 m 4 5 l B* n 6 7 m 10 8 l f*\n"
    )
    scalar = evidence._fast_scan_pure_vector_stream(raw, compute_exact_fingerprint=True)
    fast = evidence._fast_scan_pure_vector_stream(raw)
    for key in ("path_bbox_pt", "content_bbox_pt", "vector_op_count", "operator_counts"):
        assert fast[key] == scalar[key]
    assert fast["sample_path_pts"] == scalar["sample_path_pts"][:len(fast["sample_path_pts"])]


def test_state_token_prefilter_preserves_delimiters_and_all_supported_operators():
    raw = b" ".join([
        b"q Q cm CS cs gs ri RG rg Tf TL Tc Tw Tz Ts Tr d K k w J j M G g i",
        b"/q qfoo _cm xRG cm/ TF[ q% 2Q Q] i. RG7 /Tr Tc% K+",
    ]) * 200
    for pattern, initials in (
        (evidence._FAST_STATE_OP_FIND_RE, evidence._STATE_INITIALS),
        (evidence._VEC_INLINE_GSTATE_OP_RE, evidence._INLINE_INITIALS),
    ):
        assert [m.span() for m in evidence._state_matches(raw, pattern, initials)] == [
            m.span() for m in pattern.finditer(raw)
        ]
