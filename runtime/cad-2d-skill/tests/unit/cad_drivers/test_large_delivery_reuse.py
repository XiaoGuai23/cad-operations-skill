"""Repeat delivery may share immutable artifacts, never a mutable Drawing or verdict."""

from __future__ import annotations

import hashlib
from pathlib import Path
import shutil

import ezdxf
import pytest

from cad_skill_core.cad_drivers import _delivery_reuse as reuse, vector_pdf_delivery as plots


# Stay above the 512 KiB threshold even with single-byte line endings.
_LINE_COUNT = 5200


@pytest.fixture
def sheet(tmp_path, monkeypatch):
    monkeypatch.setattr(reuse, "_drawings", {})
    monkeypatch.setattr(reuse, "_plots", {})
    path = tmp_path / "sheet.dxf"
    doc = ezdxf.new("R2010")
    doc.units = 4
    msp = doc.modelspace()
    for i in range(_LINE_COUNT):
        x, y = i % 100, i // 100
        msp.add_line((x, y), (x + 0.25, y + 0.5))
    with path.open("w", encoding=doc.output_encoding, newline="\n") as stream:
        doc.write(stream)
    assert reuse.large_dxf(path)
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


def _read(path, digest, role="source"):
    return reuse.private_copy(path, digest, role, plots._private_drawing, plots._check_delivery_file)


def test_source_graph_reuse_is_invalidated_by_byte_changes_even_with_same_file_stat(sheet, monkeypatch):
    import os
    from cad_skill_core.revision import dwg_ecosystem as graph

    path, digest = sheet
    monkeypatch.setattr(graph, "_DXF_GRAPH_DIGEST_SHA_CACHE", {})
    doc = _read(path, digest)
    initial = graph._standalone_delivery_graph(path, digest, doc)
    expected = initial["digest_sha256"]
    initial["digest_sha256"] = "changed-by-caller"
    doc.modelspace()[0].dxf.end = (50, 50)
    with monkeypatch.context() as scoped:
        scoped.setattr(graph, "read_dxf_readonly_cached", lambda *_: pytest.fail("duplicate parse"))
        assert graph.compute_dxf_entity_graph_digest(path)["digest_sha256"] == expected
    original = path.stat()
    payload = path.read_bytes()
    changed = payload.replace(b"\n0.25\n", b"\n0.75\n", 1)
    assert payload != changed
    path.write_bytes(changed)
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert graph.compute_dxf_entity_graph_digest(path)["digest_sha256"] != expected


def test_source_graph_never_caches_when_input_changed_during_computation(sheet, monkeypatch):
    from cad_skill_core.revision import dwg_ecosystem as graph

    path, digest = sheet
    monkeypatch.setattr(graph, "_DXF_GRAPH_DIGEST_SHA_CACHE", {})
    doc = _read(path, digest)
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="DXF changed"):
        graph._standalone_delivery_graph(path, digest, doc)
    assert digest not in graph._DXF_GRAPH_DIGEST_SHA_CACHE


def test_external_reference_never_uses_single_file_graph_cache(sheet, monkeypatch):
    from cad_skill_core.revision import dwg_ecosystem as graph

    path, _ = sheet
    doc = ezdxf.readfile(path)
    doc.add_xref_def("relative-source.dxf", "EXT")
    doc.saveas(path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(graph, "_DXF_GRAPH_DIGEST_SHA_CACHE", {})
    external = _read(path, digest)
    assert not reuse._standalone(external)
    record = graph._standalone_delivery_graph(path, digest, external)
    assert record["xref_count"] == 1
    assert digest not in graph._DXF_GRAPH_DIGEST_SHA_CACHE


def test_private_parse_is_bound_to_the_exact_bytes_even_during_a_temporary_swap(sheet, monkeypatch):
    path, digest = sheet
    original = path.read_bytes()
    other = original.replace(b"AcDbLine", b"AcDbLinx", 1)
    assert other != original
    parse = reuse.parse_dxf_bytes

    def swap_during_parse(payload):
        assert payload == original
        path.write_bytes(other)
        try:
            return parse(payload)
        finally:
            path.write_bytes(original)

    monkeypatch.setattr(reuse, "parse_dxf_bytes", swap_during_parse)
    first = _read(path, digest)
    assert len(first.modelspace()) == _LINE_COUNT
    monkeypatch.setattr(reuse, "parse_dxf_bytes", lambda _: pytest.fail("snapshot was not used"))
    assert _read(path, digest).modelspace()[0].dxf.end == (0.25, 0.5, 0)


def test_exact_bytes_return_detached_readbacks_with_current_paths(sheet, tmp_path, monkeypatch):
    path, digest = sheet
    source = _read(path, digest)
    reopened = _read(path, digest, "readback")
    assert reuse.has_snapshot("source", digest) and reuse.has_snapshot("readback", digest)
    seed = str(reopened.entitydb.handles)
    reopened.modelspace()[0].dxf.start = (17, 19)
    reopened.layers.get("0").lock()
    reopened.modelspace().add_circle((1, 2), 3)
    assert not source.layers.get("0").is_locked() and len(source.modelspace()) == _LINE_COUNT

    other = tmp_path / "readback.dxf"
    shutil.copyfile(path, other)
    monkeypatch.setattr(plots, "_private_drawing", lambda p: pytest.fail(f"redundant parse of {p}"))
    copy = _read(other, digest, "readback")
    assert copy is not reopened and copy is not source
    assert Path(copy.filename) == other and len(copy.modelspace()) == _LINE_COUNT
    assert copy.modelspace()[0].doc is copy and copy.modelspace()[0].dxf.start == (0, 0, 0)
    assert str(copy.entitydb.handles) == seed
    probe = plots._probe_readback_entity(copy)
    assert probe and all(probe[k] for k in ("translated", "removed", "original_unchanged"))
    other.write_bytes(other.read_bytes().replace(b"AcDbLine", b"AcDbLinx", 1))
    with pytest.raises(ValueError, match="changed"):
        _read(other, digest, "readback")


def test_replot_binding_does_not_escape_scope_or_cross_engines(sheet):
    path, digest = sheet
    doc = _read(path, digest)
    with reuse.plotting(doc, digest, "source"):
        assert reuse.plot_digest(doc, "source") == digest
        assert reuse.plot_digest(doc, "readback") is None
        assert reuse.plot_digest(_read(path, digest), "source") is None
        with reuse.plotting(doc, None, "readback"):
            assert reuse.plot_digest(doc, "source") is None
        assert reuse.plot_digest(doc, "source") == digest
    assert reuse.plot_digest(doc, "source") is None
    meta = {"pages": [{"layout": "Model"}]}
    reuse.remember_plot("reportlab", (digest,), b"primary", meta)
    meta["pages"].clear()
    assert reuse.previous_plot("matplotlib", (digest,)) is None
    assert reuse.previous_plot("reportlab", (digest, 8.0)) is None
    assert reuse.previous_plot("reportlab", (digest,))[1]["pages"][0]["layout"] == "Model"


def test_primary_reuse_still_checks_new_output_and_distinguishes_plot_options(sheet, tmp_path, monkeypatch):
    path, digest = sheet
    doc = _read(path, digest)
    checked = []
    verify = plots.verify_pdf_ctb_plot_styles

    def inspect(src, dst, **kwargs):
        checked.append(dst.name)
        assert dst.read_bytes() == kwargs["_pdf_bytes"]
        return verify(src, dst, **kwargs)

    monkeypatch.setattr(plots, "verify_pdf_ctb_plot_styles", inspect)
    with reuse.plotting(doc, digest, "source"):
        first = plots.export_dxf_vector_pdf_with_ctb(path, tmp_path / "first.pdf", doc=doc)
        first["pages"][0]["page_size_pt"] = (0, 0)
        first["ctb_stream_verification"]["status"] = "changed"
        again = plots.export_dxf_vector_pdf_with_ctb(path, tmp_path / "again.pdf", doc=doc)
        assert not first["render_reused"]
        if "reportlab" in reuse._plots:  # Font resources may be unavailable on a headless host.
            assert again["render_reused"] and first["sha256"] == again["sha256"]
        assert again["pages"][0]["page_size_pt"] != (0, 0)
        assert again["ctb_stream_verification"]["status"] == "passed"
        with monkeypatch.context() as change:
            scale = plots._reportlab_cap_scale
            change.setattr(plots, "_reportlab_cap_scale", lambda name: scale(name) * 1.1)
            new_metrics = plots.export_dxf_vector_pdf_with_ctb(path, tmp_path / "metrics.pdf", doc=doc)
            assert not new_metrics["render_reused"]
        changed = plots.export_dxf_vector_pdf_with_ctb(path, tmp_path / "margin.pdf", doc=doc, margin_mm=9)
        assert not changed["render_reused"]
        mono = plots.export_dxf_vector_pdf_with_ctb(
            path, tmp_path / "mono.pdf", doc=doc, margin_mm=9, ctb_source="monochrome.ctb",
        )
        assert not mono["render_reused"]
    doc.modelspace().add_circle((100, 100), 5)
    direct = plots.export_dxf_vector_pdf_with_ctb(path, tmp_path / "direct.pdf", doc=doc)
    assert not direct["render_reused"] and direct["primitive_count"] == first["primitive_count"] + 1
    assert checked == ["first.pdf", "again.pdf", "metrics.pdf", "margin.pdf", "mono.pdf", "direct.pdf"]


def test_replot_uses_actual_readback_digest_and_nonplot_state(sheet, tmp_path):
    path, digest = sheet
    doc = _read(path, digest, "readback")
    with reuse.plotting(doc, digest, "readback"):
        def render(name, **kwargs):
            return plots._export_dxf_matplotlib_pdf(
                path, tmp_path / name, layout_names=["Model"], doc=doc, **kwargs,
            )

        first = render("first.pdf")
        assert first and not first["render_reused"]
        second = render("second.pdf")
        assert second and second["render_reused"] and second["sha256"] == first["sha256"]
        third = render("third.pdf", extra_non_plottable_layers=["SPARE"])
        assert third and not third["render_reused"]
        assert Path(second["pdf_path"]).name == "second.pdf"
    assert not doc.layers.get("0").is_off()


def test_replot_deflate_is_scoped_and_cache_respects_primary_size(sheet, tmp_path, monkeypatch):
    import matplotlib as mpl
    from matplotlib.backends.backend_pdf import PdfPages
    from pypdf import PdfReader

    path, digest = sheet
    doc = _read(path, digest, "readback")
    levels = []
    save = PdfPages.savefig

    def record(self, *args, **kwargs):
        levels.append(mpl.rcParams["pdf.compression"])
        return save(self, *args, **kwargs)

    monkeypatch.setattr(PdfPages, "savefig", record)

    def render(name, size=None):
        return plots._export_dxf_matplotlib_pdf(
            path, tmp_path / name, layout_names=["Model"], doc=doc, primary_pdf_size=size,
        )

    with reuse.plotting(doc, digest, "readback"), mpl.rc_context({"pdf.compression": 6}):
        first = render("fast.pdf", 400_000)
        again = render("fast-again.pdf", 400_001)
        assert first and not first["render_reused"] and first["size"] <= 400_000
        assert again and again["render_reused"] and again["sha256"] == first["sha256"]
        normal = render("default.pdf")
        assert normal and not normal["render_reused"]
        assert levels == [1, 6] and mpl.rcParams["pdf.compression"] == 6
        def page_bytes(info):
            return PdfReader(info["pdf_path"]).pages[0].get_contents().get_data()
        assert page_bytes(first) == page_bytes(normal)
        assert render("default-again.pdf", 400_000)["render_reused"]
        with mpl.rc_context({"pdf.compression": 3}):
            render("custom.pdf", 50)
            assert levels == [1, 6, 3] and mpl.rcParams["pdf.compression"] == 3

        # Simulate a larger fast copy while preserving a valid PDF with comments.
        def padded(self, *args, **kwargs):
            record(self, *args, **kwargs)
            if mpl.rcParams["pdf.compression"] == 1:
                import random
                noise = random.Random(42).randbytes(440_000).hex().encode("ascii")
                self._file.write(b"%" + noise + b"\n")

        monkeypatch.setattr(PdfPages, "savefig", padded)
        reuse._plots.clear()
        fallback = render("fallback.pdf", 400_000)
        assert fallback and levels[-2:] == [1, 6] and fallback["size"] <= 400_000
        assert render("fallback-again.pdf", 400_000)["render_reused"]
        reuse._plots.clear()
        big = render("big.pdf", 400_001)
        assert big["size"] > 400_000
        assert render("big-again.pdf", 400_001)["render_reused"]
        assert not render("small.pdf", 400_000)["render_reused"]
        assert levels[-2:] == [1, 6]
