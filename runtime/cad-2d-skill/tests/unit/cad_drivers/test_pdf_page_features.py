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


def test_early_primary_index_only_reuses_the_exact_plotted_bytes(tmp_path, monkeypatch):
    a = _pdf(tmp_path / "source.pdf")
    b = _pdf(tmp_path / "comparison.pdf")
    digest = evidence.sha256_file(a)
    size = a.stat().st_size
    capture = evidence._extract_page_signature
    calls = []

    def watch(*args, **kwargs):
        calls.append(kwargs["fast_cross_engine"])
        return capture(*args, **kwargs)

    monkeypatch.setattr(evidence, "_extract_page_signature", watch)
    evidence._prepare_plot_page(a, digest, size)
    assert calls == [True]
    result = evidence.compare_pdf_pages_independent(a, b, cross_engine=True)
    assert result["status"] == "passed" and calls == [True]
    a.write_bytes(a.read_bytes().replace(b"DN105", b"DN150"))
    changed = evidence.compare_pdf_pages_independent(a, b, cross_engine=True)
    assert changed["status"] == "failed" and calls == [True, True]
    assert "PDF_PAGE_TEXT_MISMATCH" in changed["pages"][0]["issues"]
    # Re-evaluate the current requirements even on identical pages.
    assert evidence.compare_pdf_pages_independent(
        b, b, cross_engine=True, forbidden_texts_per_page=[["DN105"]]
    )["status"] == "failed"


def test_early_primary_index_rejects_changed_or_unreadable_files(tmp_path):
    path = _pdf(tmp_path / "plot.pdf")
    digest, size = evidence.sha256_file(path), path.stat().st_size
    evidence._prepare_plot_page(path, digest, size - 1)
    path.write_bytes(path.read_bytes().replace(b"DN105", b"DN150"))
    evidence._prepare_plot_page(path, digest, size)
    path.unlink()
    evidence._prepare_plot_page(path, digest, size)
    assert not evidence._PAGE_FEATURES


def test_early_pixels_are_bound_to_content_and_final_render_scale(tmp_path):
    pytest.importorskip("pypdfium2")
    a = _pdf(tmp_path / "primary.pdf")
    digest = evidence.sha256_file(a)
    evidence._prepare_plot_page(a, digest, a.stat().st_size)
    light_key = ("pixels", digest, 0, False, None)
    first = evidence._page_feature(light_key)
    assert isinstance(first, evidence._PagePixels)
    # A larger companion causes the final comparison to choose another
    # scale. Its exact pixels and the comparison must be recomputed.
    b = tmp_path / "larger.pdf"
    raw = a.read_bytes()
    b.write_bytes(raw.replace(b"startxref", b"%" + b" " * 450000 + b"\nstartxref"))
    report = evidence.compare_pdf_pages_independent(a, b, cross_engine=True)
    assert report["raster_engine_used"]
    second = evidence._page_feature(("pixels", digest, 0, True, None))
    assert first.scale != second.scale
    evidence._PAGE_FEATURES.clear()
    assert report == evidence.compare_pdf_pages_independent(a, b, cross_engine=True)


def test_unavailable_prefetch_worker_never_grants_a_pass(tmp_path, monkeypatch):
    import concurrent.futures
    a = _pdf(tmp_path / "primary.pdf")
    b = _pdf(tmp_path / "changed.pdf", label="DN150")

    def unavailable(*args, **kwargs):
        raise RuntimeError("no worker available")

    monkeypatch.setattr(concurrent.futures.ThreadPoolExecutor, "submit", unavailable)
    evidence._prepare_plot_page(a, evidence.sha256_file(a), a.stat().st_size)
    result = evidence.compare_pdf_pages_independent(a, b, cross_engine=True)
    assert result["status"] == "failed"
    assert "PDF_PAGE_TEXT_MISMATCH" in result["pages"][0]["issues"]


def test_stream_evidence_never_indexes_bytes_with_an_earlier_snapshot_key(tmp_path, monkeypatch):
    path = _pdf(tmp_path / "stream.pdf")
    raw = path.read_bytes()
    original = evidence.sha256_file
    digest = original(path)
    monkeypatch.setattr(evidence, "_PDF_STREAM_DIGEST_SHA_CACHE", {})
    reads = []

    def replaced(p):
        if not reads:
            reads.append(p)
            path.write_bytes(raw.replace(b"DN105", b"DN150"))
            return digest
        path.write_bytes(raw)
        return original(p)

    monkeypatch.setattr(evidence, "sha256_file", replaced)
    with pytest.raises(ValueError, match="changed"):
        evidence.compute_pdf_stream_digest(path, require_painted=True)
    assert not evidence._PDF_STREAM_DIGEST_SHA_CACHE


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
