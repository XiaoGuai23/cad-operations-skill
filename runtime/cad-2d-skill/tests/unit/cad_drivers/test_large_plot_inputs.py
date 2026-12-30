"""Independent PDF replot reuse requires a private, content-bound drawing."""

import hashlib
import os

import ezdxf
import pytest

from cad_skill_core.cad_drivers import _delivery_reuse as reuse
from cad_skill_core.cad_drivers import delivery_evidence, native_ops, vector_pdf_delivery as plots


def test_pdf_only_replot_uses_source_bytes_but_never_another_role(tmp_path, monkeypatch):
    monkeypatch.setattr(reuse, "_drawings", {})
    monkeypatch.setattr(reuse, "_plots", {})
    monkeypatch.setattr(native_ops, "probe_dwg_converter_status", lambda **kw: {"export_ready": False})
    compare = delivery_evidence.compare_pdf_pages_independent
    compared = []

    def inspect(primary, secondary, **kwargs):
        assert primary.is_file() and secondary.is_file()
        assert primary.read_bytes() != secondary.read_bytes()
        compared.append((primary, secondary))
        return compare(primary, secondary, **kwargs)

    monkeypatch.setattr(delivery_evidence, "compare_pdf_pages_independent", inspect)
    doc = ezdxf.new("R2010")
    doc.units = 4
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
    for i in range(5200):
        x, y = (i % 100) * 4, (i // 100) * 5
        msp.add_line((x, y), (x + 0.25, y + 0.5))
    path = tmp_path / "source.dxf"
    doc.saveas(path)
    assert reuse.large_dxf(path)

    def export(name):
        result = plots.run_opensource_vector_delivery_verification(path, tmp_path / name)
        check = result["checks"]["pdf_independent_replot_compare"]
        assert check["status"] == "passed"
        return check["replot_render_reused"]

    assert not export("cold")
    assert export("warm")
    assert len(compared) == 2 and compared[0] != compared[1]
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    # Identical bytes as a verified DWG readback still require that role's own render.
    reopened = reuse.private_copy(path, digest, "readback", plots._private_drawing, plots._check_delivery_file)
    original = plots._export_dxf_matplotlib_pdf
    captured = {}

    def record(p, target, **kw):
        captured.update(kw)
        return original(p, target, **kw)

    monkeypatch.setattr(plots, "_export_dxf_matplotlib_pdf", record)
    assert export("same_source")
    captured["doc"] = reopened
    with reuse.plotting(reopened, digest, "readback"):
        assert not original(path, tmp_path / "from_dwg.pdf", **captured)["render_reused"]
    assert not export("source_again")
    assert export("repeat")

    initial = path.stat()
    before = path.read_bytes()
    changed = before.replace(b"\n0.25", b"\n0.75", 1)
    assert before != changed
    path.write_bytes(changed)
    os.utime(path, ns=(initial.st_atime_ns, initial.st_mtime_ns))
    assert not export("changed")
    assert len(compared) == 6


def _model():
    doc = ezdxf.new("R2010")
    doc.layers.add("结构", color=3)
    layout = doc.modelspace()
    layout.add_line((-4.75, 3.2), (17, 0.0), dxfattribs={"layer": "结构"})
    hatch = layout.add_hatch(color=2)
    hatch.paths.add_polyline_path([(0, 0), (5, 0), (5, 4), (0, 4)], is_closed=True)
    layout.add_arc((-3, 2), 4.2, 75, 189)
    layout.add_lwpolyline([(0, 0, 0.2), (5, 3, -0.5), (6, 7)], format="xyb", close=True)
    layout.add_text("安全阀 Ø120", dxfattribs={"height": 3, "insert": (2.5, 5.0)})
    layout.add_mtext(r"{\W0.9;说明\P材质 Q355B}", dxfattribs={"char_height": 2}).set_location((1, 10))
    layout.add_circle((3, 5), 1)
    return doc


def _encoded(doc):
    import io

    text = io.StringIO()
    doc.write(text)
    return text.getvalue().encode("utf-8")


@pytest.mark.parametrize("crlf", [True, False])
def test_plain_plot_entities_are_real_bound_entities_with_identical_order_and_tags(crlf):
    from ezdxf.lldxf.tagwriter import TagCollector
    from cad_skill_core.cad_drivers._plot_sheet import prepare_plain_model
    from cad_skill_core.dxf_safety import parse_dxf_bytes
    from cad_skill_core.revision.dwg_ecosystem import compute_dxf_entity_graph_digest

    data = _encoded(_model())
    if crlf:
        data = data.replace(b"\n", b"\r\n")
    original = parse_dxf_bytes(data)
    doc, snapshot = prepare_plain_model(data)
    assert doc is not None and doc.dxfversion == original.dxfversion
    assert str(doc.entitydb.handles) == str(original.entitydb.handles)
    assert set(doc.entitydb.keys()) == set(original.entitydb.keys())
    for old, new in zip(original.modelspace(), doc.modelspace(), strict=True):
        assert TagCollector.dxftags(new) == TagCollector.dxftags(old)
        assert new.doc is doc and doc.entitydb[new.dxf.handle] is new
        assert new.get_layout() is doc.modelspace()
    assert compute_dxf_entity_graph_digest(doc) == compute_dxf_entity_graph_digest(original)
    assert not doc.audit().errors
    assert doc.modelspace()[0].translate(1, 0, 0).dxf.start.x == -3.75
    doc.layers.get("结构").off()
    doc.modelspace()[1].paths[0].vertices[1] = (100.0, 22.0, 0.0)
    doc.modelspace()[3].lwpoints.values[0, 0] = 700
    doc.modelspace()[4].dxf.text = "已修改"
    for _ in range(2):
        clone = snapshot.copy()
        assert clone is not doc and clone.layers.get("结构").is_on()
        assert compute_dxf_entity_graph_digest(clone) == compute_dxf_entity_graph_digest(original)
        for old, copied in zip(original.modelspace(), clone.modelspace(), strict=True):
            assert copied.doc is clone and clone.entitydb[copied.dxf.handle] is copied
            assert TagCollector.dxftags(copied) == TagCollector.dxftags(old)
        assert not clone.audit().errors
        clone.modelspace()[0].dxf.start = (40, 13)
        clone.layers.get("结构").off()


@pytest.mark.parametrize("situation", ["group", "truecolor", "xdata", "hidden", "link", "layout", "layer_off"])
def test_non_plain_models_fall_back_without_losing_attributes(situation):
    from cad_skill_core.cad_drivers._plot_sheet import prepare_plain_model
    from cad_skill_core.dxf_safety import parse_dxf_bytes
    from cad_skill_core.revision.dwg_ecosystem import compute_dxf_entity_graph_digest

    doc = _model()
    line = doc.modelspace()[0]
    if situation == "group":
        doc.groups.new().set_data([line, doc.modelspace()[2]])
    elif situation == "truecolor":
        line.rgb = (50, 100, 150)
    elif situation == "xdata":
        doc.appids.new("CUSTOM_DATA")
        line.set_xdata("CUSTOM_DATA", [(1000, "important")])
    elif situation == "hidden":
        line.dxf.invisible = 1
    elif situation == "link":
        doc.blocks.new("A").add_circle((0, 0), 2)
        doc.modelspace().add_blockref("A", (40, 12))
    elif situation == "layout":
        doc.layout().add_line((0, 5), (12, 5))
    else:
        doc.layers.get("结构").off()
    data = _encoded(doc)
    if situation != "layer_off":
        assert prepare_plain_model(data) is None
    expected, result = parse_dxf_bytes(data), reuse.parse_dxf_bytes(data)[0]
    assert compute_dxf_entity_graph_digest(result) == compute_dxf_entity_graph_digest(expected)
    assert not result.audit().errors
    if situation == "xdata":
        assert result.modelspace()[0].get_xdata("CUSTOM_DATA")[0].value == "important"
    elif situation == "group":
        assert any(len(group) == 2 for _, group in result.groups)


def test_noncanonical_records_never_enter_the_plain_model_path():
    from cad_skill_core.cad_drivers._plot_sheet import prepare_plain_model

    doc = _model()
    payload = _encoded(doc)
    first, second = [e.dxf.handle.encode("ascii") for e in list(doc.modelspace())[:2]]
    for old, new in [
        (b"AcDbLine\n", b"AcDbLinx\n"),
        (b"\n 20\n3.2\n", b"\n 21\n3.2\n"),
        (b"\n-4.75\n", b"\nnan\n"),
        (b"\n-4.75\n", b"\n1e5000\n"),
        (b"\n  5\n" + first + b"\n", b"\n  5\n" + second + b"\n"),
        (b"\n  2\nENTITIES\n", b"\n  2\nENTITIES\n  0\nENDSEC\n  0\nSECTION\n  2\nENTITIES\n"),
        (b"AC1024\n", b"AC1015\n"),
    ]:
        assert old in payload
        assert prepare_plain_model(payload.replace(old, new, 1)) is None
    assert prepare_plain_model(b"AutoCAD Binary DXF\r\n\x1a\x00" + payload) is None
    assert prepare_plain_model(payload.replace(b"\n  0\nEOF\n", b"")) is None


@pytest.mark.parametrize("first_eof", [b"  0\nEOF\n", b"0\nEOF\n"])
def test_model_after_early_eof_is_not_part_of_source_or_plot(first_eof):
    from cad_skill_core.cad_drivers._plot_sheet import prepare_plain_model
    from cad_skill_core.dxf_safety import parse_dxf_bytes

    doc = ezdxf.new("R2010")
    doc.modelspace().add_line((1, 2), (3, 4))
    start = b"  0\nSECTION\n  2\nENTITIES\n"
    end = b"  0\nENDSEC\n"
    before, model = _encoded(doc).split(start)
    body, after = model.split(end, 1)
    # A complete empty drawing, followed by unrelated but well-formed sections.
    # Group codes allow leading spaces, so EOF need not match the final spelling.
    payload = (before + after.removesuffix(b"  0\nEOF\n") + first_eof
               + b"  0\nSECTION\n  2\nOTHER\n" + end + start + body + end + b"  0\nEOF\n")
    assert len(parse_dxf_bytes(payload).modelspace()) == 0
    assert prepare_plain_model(payload) is None
    assert len(reuse.parse_dxf_bytes(payload)[0].modelspace()) == 0


def test_pattern_uses_exact_storage_and_rejects_complex_hatches():
    from ezdxf.lldxf.tagwriter import TagCollector
    from cad_skill_core.cad_drivers._plot_sheet import prepare_plain_model
    from cad_skill_core.dxf_safety import parse_dxf_bytes

    doc = _model()
    hatch = doc.modelspace().add_hatch()
    hatch.paths.add_polyline_path([(-7, 1), (16, 2), (16, 15), (0, 14)], is_closed=True)
    hatch.set_pattern_fill("ANSI31", angle=37.5, scale=0.83)
    data = _encoded(doc)
    reopened, snapshot = prepare_plain_model(data)
    assert reopened is not None
    expected = parse_dxf_bytes(data).modelspace()[-1]
    assert TagCollector.dxftags(reopened.modelspace()[-1]) == TagCollector.dxftags(expected)
    assert reopened.modelspace()[-1].dxfattribs() == expected.dxfattribs()
    reopened.modelspace()[-1].pattern.lines[0].angle += 5
    assert TagCollector.dxftags(snapshot.copy().modelspace()[-1]) == TagCollector.dxftags(expected)
    hatch.paths.add_polyline_path([(2, 3), (5, 3), (5, 6), (2, 6)], is_closed=True, flags=0)
    assert prepare_plain_model(_encoded(doc)) is None
    assert len(reuse.parse_dxf_bytes(_encoded(doc))[0].modelspace()[-1].paths) == 2


@pytest.mark.parametrize("base, x1, delta", [(0, 100, 1e-13), (0, 85, 1e-13), (1e8, 100, 1e-5)])
def test_near_coincident_hatch_edges_match_ezdxf(base, x1, delta):
    from ezdxf.render import hatching

    hatch = ezdxf.new().modelspace().add_hatch()
    hatch.set_pattern_fill("HORIZONTAL", definition=[[0, (0, 0), (0, 1), []]])
    # A near-collinear edge straddles the baseline. Include a translated case
    # in which relative tolerance makes two distinct vertices coincide.
    hatch.paths.add_polyline_path([
        (0, base - 2), (100, base - 2), (100, base - delta),
        (x1, base + delta), (x1, base + 2), (0, base + 2),
    ], is_closed=True)
    expected = list(hatching.hatch_entity(hatch, jiggle_origin=False))
    actual = list(plots._plot_hatch_segments(hatch, hatching))
    assert actual == expected


@pytest.mark.parametrize("pattern", ["ANSI31", "ANSI32", "ANSI33"])
def test_plot_hatch_endpoints_match_ezdxf_including_origin_angle_and_islands(pattern):
    from ezdxf.render import hatching

    doc = ezdxf.new()
    for angle in (0.0, -45, 3.25, 45, 135.3, 274.9):
        for x, y in ((0, 0), (-9, 3), (302.34, 234.25), (19.88, -18.6)):
            hatch = doc.modelspace().add_hatch()
            hatch.set_pattern_fill(pattern, scale=0.4, angle=angle)
            hatch.paths.add_polyline_path([(x, y), (x + 7, y), (x + 6, y + 10), (x, y + 10)], is_closed=True)
            for island in (False, True):
                if island:
                    hatch.paths.add_polyline_path([(x + 1, y + 1), (x + 4, y + 1), (x + 4, y + 5)], flags=0)
                expected = hatching.hatch_entity(hatch, jiggle_origin=False)
                actual = plots._plot_hatch_segments(hatch, hatching)
                for (a, b), (p, q) in zip(actual, expected, strict=True):
                    assert (a.x, a.y, b.x, b.y) == (p.x, p.y, q.x, q.y)


def test_pdf_text_translation_tokens_preserve_all_operators_text_and_bounds():
    scan = delivery_evidence._fast_scan_text_stream_runs
    data = (
        b"q 1 0 0 1 4 2 cm BT /F1 11 Tf 1 0 0 1 -10.5 12 Tm (a\\050b\\051) Tj\n"
        b"1 0 0 1 15.42 -8.92 Tm [(b) 2 <41>] TJ 0.8 0 0 1 21 44 Tm (C) Tj ET Q\n"
        b"BT 1 0 0 1 0 0 Tm (B) Tj 1 0 0 1 3 4 TmX (D) Tj ET"
    )
    for cmaps in (None, {b"/F1": (1, {i: chr(i) for i in range(32, 127)})}):
        # Tabs force the general operand parser without changing PDF semantics.
        result = scan(data, {}, cmaps)
        assert result == scan(data.replace(b"1 0 0 1 ", b"1\t0 0 1 "), {}, cmaps)
        assert result[2]["Tm"] == 4 and result[2]["TmX"] == 1
        assert len(result[0]) == 5


def test_native_wire_encoder_keeps_every_subpath_and_duplicate_segment():
    import numpy as np
    pytest.importorskip("matplotlib")
    source = [(1.19, -0.81), (2, 2), (2, 2), (7, 91.49), (9.12, 0)]
    points = np.asarray(source * 1200, dtype=np.float64)
    commands = plots._matplotlib_wire_commands(points, [3, 2] * 1200)
    assert commands is not None
    assert commands.count("S") == 2
    tokens = " ".join(commands).split()
    coords = []
    ops = []
    for tok in tokens:
        if tok in ("m", "l"):
            ops.append(tok)
        elif tok != "S":
            coords.append(float(tok))
    assert ops == ["m", "l", "l", "m", "l"] * 1200
    assert coords == points.ravel().tolist()
    points[2, 1] = np.nan
    assert plots._matplotlib_wire_commands(points, [3, 2] * 1200) is None


def test_large_pdf_comparison_keeps_raster_serial_and_falls_back_if_threads_unavailable(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from reportlab.pdfgen.canvas import Canvas

    left, right = tmp_path / "primary.pdf", tmp_path / "independent.pdf"
    for path in (left, right):
        canvas = Canvas(str(path), pageCompression=0)
        for row in range(4000):
            y = 10 + row / 9
            canvas.line(11, y, 320 + row % 8, y)
        canvas.save()
        assert path.stat().st_size > 64 * 1024

    parent = threading.get_ident()
    called = []
    raster = delivery_evidence._optional_raster_page_diff
    features = delivery_evidence._comparison_page_features

    def checked_raster(*args):
        assert threading.get_ident() == parent
        called.append("raster")
        return raster(*args)

    def checked_features(*args):
        called.append("vector")
        return features(*args)

    def unavailable(*args, **kw):
        raise RuntimeError("thread quota exceeded")

    monkeypatch.setattr(delivery_evidence, "_optional_raster_page_diff", checked_raster)
    monkeypatch.setattr(delivery_evidence, "_comparison_page_features", checked_features)
    actual = delivery_evidence.compare_pdf_pages_independent(left, right, cross_engine=True)
    assert actual["status"] == "passed"
    assert sorted(called) == ["raster", "vector", "vector"]
    called.clear()
    monkeypatch.setattr(ThreadPoolExecutor, "submit", unavailable)
    sequential = delivery_evidence.compare_pdf_pages_independent(left, right, cross_engine=True)
    assert sequential == actual
    assert called == ["raster", "vector", "vector"]
