"""Delivery isolation. All converter processes in this file are test doubles."""
from hashlib import sha256
from pathlib import Path
import subprocess

import ezdxf
import pytest
from pypdf import PdfReader

from cad_skill_core.cad_drivers import native_ops, roundtrip, vector_pdf_delivery as plots
from cad_skill_core.dxf_metadata import save_dxf
from cad_skill_core.dxf_safety import parse_dxf_bytes, read_dxf_readonly_cached, readonly_dxf_parse_scope
from cad_skill_core.writer_copy import check_writer_fields


def _plate(tmp_path):
    doc = ezdxf.new("R2018")
    doc.units = 4
    doc.layers.add("PART", color=7)
    msp = doc.modelspace()
    msp.add_line((0, 0), (80, 0), dxfattribs={"layer": "PART"})
    msp.add_circle((40, 25), 10, dxfattribs={"layer": "PART"})
    msp.add_text("DN150", height=3.5, dxfattribs={"insert": (12, 46), "layer": "PART"})
    path = tmp_path / "plate.dxf"
    doc.saveas(path)
    return path


def _simulated_pair(tmp_path, monkeypatch, source, *, large=False, alter=None, reintroduce_fields=False):
    """Run these standalone process doubles independently of local installations."""
    from cad_skill_core.cad_drivers import offline_engines

    # The doubles below are standalone paths. An installed bundle would
    # correctly reject them, then try a *real* fallback on the user's machine.
    # Isolate discovery along with the CLI lookup, not the integrity checks.
    monkeypatch.setattr(offline_engines, "bundle_root", lambda: None)
    monkeypatch.setattr(offline_engines, "bundle_needs_repair", lambda: False)
    pair = {name: tmp_path / name for name in ("dxf2dwg", "dwg2dxf")}
    for exe in pair.values():
        exe.write_bytes(b"fixture")
    monkeypatch.setattr(plots, "_LIBREDWG_ROUNDTRIP_CACHE", {})
    monkeypatch.setattr(native_ops, "_find_libredwg_cli", pair.get)
    monkeypatch.setattr(native_ops, "probe_dwg_converter_status",
                        lambda **kw: {"active_driver": "libredwg", "export_ready": True})
    original = subprocess.run
    calls = []
    encoded = None

    def convert(args, *more, **kwargs):
        nonlocal encoded
        if args[0] not in {str(p) for p in pair.values()}:
            return original(args, *more, **kwargs)
        calls.append(Path(args[0]).name)
        target = Path(args[args.index("-o") + 1])
        if calls[-1] == "dxf2dwg":
            # Capture the encoder's actual staged input. Reading the original
            # again loses the export transformations made on the private copy.
            assert source.is_file()
            encoded = Path(args[-1]).read_bytes()
            check_writer_fields(encoded)
            # The staged pair now goes through the same header check as a saved
            # receipt. Supply an R2018 section offset and version in the double.
            header = bytearray(512)
            header[:6] = b"AC1032"
            header[13:17] = (128).to_bytes(4, "little")
            header[19:21] = (30).to_bytes(2, "little")
            target.write_bytes(header)
        else:
            # An independent readback that can be distinguished from the source
            # without changing plotted geometry or render order.
            assert encoded is not None
            doc = parse_dxf_bytes(encoded)
            doc.layers.add("READBACK_ONLY")
            if alter is not None:
                alter(doc)
            if reintroduce_fields:
                doc.saveas(target)
            else:
                save_dxf(doc, target)
            if large:
                # Valid DXF comment groups avoid a 10,000-object test fixture.
                comment = b"999\n" + b"z" * 180 + b"\n"
                target.write_bytes(comment * 8200 + target.read_bytes())
                assert target.stat().st_size > 1_500_000
        return subprocess.CompletedProcess(args, 0)
    monkeypatch.setattr(subprocess, "run", convert)
    return calls


@pytest.mark.parametrize("side", ["source", "readback"])
def test_fast_delivery_does_not_certify_duplicate_handles_in_a_table(tmp_path, monkeypatch, side):
    from collections import OrderedDict

    def duplicate(doc):
        first = doc.linetypes.new("PA")
        doc.linetypes.new("PB").dxf.handle = first.dxf.handle

    src = _plate(tmp_path)
    if side == "source":
        doc = ezdxf.readfile(src)
        duplicate(doc)
        doc.saveas(src)
    _simulated_pair(tmp_path, monkeypatch, src, alter=duplicate if side == "readback" else None)
    monkeypatch.setattr(native_ops, "has_offline_fallback", lambda: False)
    monkeypatch.setattr(roundtrip, "_SUMMARY_CACHE", OrderedDict())
    original = src.read_bytes()
    for label in ("first", "same_file"):
        out = tmp_path / label
        result = plots.run_opensource_vector_delivery_verification(src, out)
        assert result["status"] == "failed"
        assert "DXF_DUPLICATE_HANDLE" in result["checks"]["dwg_reopen_audit"]["summary"]
        assert not (out / "plate.dwg").exists() and not plots._LIBREDWG_ROUNDTRIP_CACHE
        assert src.read_bytes() == original


def test_reintroduced_writer_fields_fail_before_publication_or_caching(tmp_path, monkeypatch):
    source = _plate(tmp_path)
    original = source.read_bytes()
    calls = _simulated_pair(tmp_path, monkeypatch, source, reintroduce_fields=True)
    for folder in ("first", "retry"):
        dest = tmp_path / folder
        report = plots.run_opensource_vector_delivery_verification(source, dest)
        check = report["checks"]["dwg_reopen_audit"]
        assert report["status"] == check["status"] == "failed"
        assert "自动写入字段" in check["summary"]
        assert not (dest / "plate.dwg").exists()
        assert source.read_bytes() == original
    assert calls == ["dxf2dwg", "dwg2dxf"] * 2


@pytest.mark.parametrize("large", [False, True])
def test_each_probe_and_replot_uses_private_reopened_drawing(tmp_path, monkeypatch, large):
    src = _plate(tmp_path)
    calls = _simulated_pair(tmp_path, monkeypatch, src, large=large)
    source_bytes = src.read_bytes()
    shared = read_dxf_readonly_cached(src)
    seed = str(shared.entitydb.handles)
    seen = []
    replot = plots._export_dxf_matplotlib_pdf

    def check_plot(path, *args, **kwargs):
        doc = kwargs["doc"]
        seen.append((Path(path), doc, "READBACK_ONLY" in doc.layers))
        return replot(path, *args, **kwargs)

    monkeypatch.setattr(plots, "_export_dxf_matplotlib_pdf", check_plot)
    for tag in ("cold", "warm"):
        with readonly_dxf_parse_scope():
            report = plots.run_opensource_vector_delivery_verification(src, tmp_path / tag, dxf_doc=shared)
        assert report["status"] == "passed", report["checks"]
        path, doc, independent = seen[-1]
        assert path.is_file() and path != src
        assert independent and doc is not shared
        assert str(shared.entitydb.handles) == seed and src.read_bytes() == source_bytes
        assert Path(doc.filename).resolve() == path.resolve()
        assert report["checks"]["dwg_reopen_audit"]["readback_dxf_sha256"] == sha256(path.read_bytes()).hexdigest()
        assert report["checks"]["dwg_reopen_audit"]["conversion_reused"] == (tag == "warm")
        geometry = report["checks"]["dxf_readback_equivalence"]["edit_geometry_check"]
        assert geometry["source_units"] == geometry["readback_units"] == 4
        assert len(geometry["source_digest"]) == 64
        assert geometry["source_digest"] == geometry["readback_digest"]
        probe = report["checks"]["representative_object_editability"]["probe"]
        first = doc.modelspace().query("LINE").first
        assert probe["entity_type"] == "LINE" and probe["handle"] == first.dxf.handle
        assert probe["layer"] == "PART" and probe["layout"] == "Model"
        assert probe["translated"] and probe["removed"] and probe["original_unchanged"]
        assert first.dxf.start == (0, 0, 0) and len(doc.modelspace()) == 3
    assert seen[0][1] is not seen[1][1]
    assert calls == ["dxf2dwg", "dwg2dxf"]


@pytest.mark.parametrize("changed", ["factor", "cached_text", "hatch", "rgb"])
def test_stale_native_content_is_never_published_or_reused(tmp_path, monkeypatch, changed):
    src = _plate(tmp_path)
    doc = ezdxf.readfile(src)
    msp = doc.modelspace()
    dim = msp.add_linear_dim(base=(40, 10), p1=(0, 0), p2=(80, 0), text="<>mm", dimstyle="Standard")
    dim.render()
    hatch = msp.add_hatch()
    hatch.paths.add_polyline_path([(8, 22), (18, 22), (18, 32), (8, 32)], is_closed=True)
    doc.saveas(src)
    initial = src.read_bytes()

    def drift(drawing):
        model = drawing.modelspace()
        native_dim = model.query("DIMENSION").first
        if changed == "factor":
            native_dim.get_dim_style().dxf.dimlfac = 10
        elif changed == "cached_text":
            native_dim.get_geometry_block().query("MTEXT").first.text = "880mm"
        elif changed == "hatch":
            model.query("HATCH").first.paths[0].vertices[1] = (17, 22, 0)
        else:
            model.query("LINE").first.rgb = (20, 80, 200)

    calls = _simulated_pair(tmp_path, monkeypatch, src, alter=drift)
    for tag in ("first", "repeat"):
        with readonly_dxf_parse_scope():
            report = plots.run_opensource_vector_delivery_verification(src, tmp_path / tag)
        check = report["checks"]["dxf_readback_equivalence"]
        assert report["status"] == check["status"] == "failed"
        assert "ROUNDTRIP_EDIT_GEOMETRY_CHANGED" in check["summary"]
        geometry = check["edit_geometry_check"]
        assert geometry["source_digest"] != geometry["readback_digest"]
        assert not (tmp_path / tag / "plate.dwg").exists()
        assert src.read_bytes() == initial
    assert calls == ["dxf2dwg", "dwg2dxf"] * 2


@pytest.mark.parametrize("setting", ["plot", "locked", "off", "frozen", "lineweight", "zero"])
def test_roundtrip_layer_settings_must_survive_without_project_rules(tmp_path, setting):
    src = _plate(tmp_path)
    doc = ezdxf.readfile(src)
    layer = doc.layers.get("0" if setting == "zero" else "PART")
    if setting in ("plot", "zero"):
        layer.dxf.plot = 0
    elif setting == "lineweight":
        layer.dxf.lineweight = 35
    else:
        {"locked": layer.lock, "off": layer.off, "frozen": layer.freeze}[setting]()
    other = tmp_path / "changed.dxf"
    doc.saveas(other)
    for a, b in ((src, other), (other, src)):
        report = roundtrip.verify_dxf_structural_equivalence(a, b)
        assert report.status == "failed"
        issue = next(i for i in report.issues if i.code == "ROUNDTRIP_LAYER_STATE_CHANGED")
        assert issue.details["layer"] == layer.dxf.name
        assert issue.details["fields"] == [{"plot": "plottable", "zero": "plottable"}.get(setting, setting)]


@pytest.mark.parametrize("setting", ["locked", "scale", "center", "layer"])
def test_roundtrip_floating_viewport_preserves_zoom_and_position(tmp_path, setting):
    src = _plate(tmp_path)
    doc = ezdxf.readfile(src)
    doc.layers.add("视口边框")
    page = doc.layouts.new("底板详图")
    page.page_setup(size=(297, 210), margins=(0, 0, 0, 0), units="mm")
    vp = page.add_viewport(center=(148, 105), size=(130, 90), view_center_point=(50, 25),
                           view_height=90, dxfattribs={"layer": "视口边框", "flags": 16384})
    before = tmp_path / "before.dxf"
    doc.saveas(before)
    vp.dxf.id = 2
    same = tmp_path / "renumbered.dxf"
    doc.saveas(same)
    assert roundtrip.verify_dxf_structural_equivalence(before, same).status == "passed"
    attr, value = {"locked": ("flags", 0), "scale": ("view_height", 180),
                   "center": ("view_center_point", (75, 25)), "layer": ("layer", "PART")}[setting]
    setattr(vp.dxf, attr, value)
    after = tmp_path / "after.dxf"
    doc.saveas(after)
    report = roundtrip.verify_dxf_structural_equivalence(before, after)
    assert report.status == "failed"
    assert "ROUNDTRIP_PAPERSPACE_VIEWPORT_DRIFT" in {i.code for i in report.issues}


@pytest.mark.parametrize("drift", [False, True])
def test_paperspace_setup_cannot_change_behind_an_unchanged_model_plot(tmp_path, monkeypatch, drift):
    from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance

    src = _plate(tmp_path)
    doc = ezdxf.readfile(src)
    sheet = doc.layouts.new("底板详图")
    sheet.page_setup(size=(297, 210), margins=(0, 0, 0, 0), units="mm")
    sheet.add_viewport(center=(148, 105), size=(130, 90), view_center_point=(40, 25), view_height=90)
    doc.saveas(src)

    def rotate_sheet(drawing):
        drawing.layouts.get("底板详图").dxf.plot_rotation = 2

    calls = _simulated_pair(tmp_path, monkeypatch, src, alter=rotate_sheet if drift else None)
    for attempt in ("first", "repeat"):
        dest = tmp_path / attempt
        report = run_unified_acceptance(
            src, tier="delivery", run_native_delivery=True, driver_preference="opensource",
            plot_layouts=["Model"], delivery_output_dir=dest,
        )
        formal = report["checks_by_id"]["formal_dwg_pdf_delivery"]
        checks = formal["evidence"]["checks"]
        check = checks["dxf_readback_equivalence"]
        assert checks["pdf_independent_replot_compare"]["status"] == "passed"
        if drift:
            assert formal["status"] == check["status"] == "failed"
            assert "布局" in formal["summary_zh"]
            assert "ROUNDTRIP_PAPERSPACE_SETUP_DRIFT" in check["summary"]
            assert not (dest / "plate.dwg").exists()
        else:
            assert formal["status"] == check["status"] == "passed"
            assert checks["dwg_reopen_audit"]["conversion_reused"] == (attempt == "repeat")
            readback = dest / ".opensource-delivery-work" / "reopen" / "readback.dxf"
            digest = roundtrip._edit_geometry_digest(ezdxf.readfile(readback))
            assert check["edit_geometry_check"]["readback_digest"] == digest
    assert calls == ["dxf2dwg", "dwg2dxf"] * (2 if drift else 1)


def test_referenced_style_drift_blocks_publication_and_reuse(tmp_path, monkeypatch):
    from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance

    src = _plate(tmp_path)
    doc = ezdxf.readfile(src)
    doc.styles.get("Standard").dxf.font = "simsun.ttc"
    doc.saveas(src)

    def changed_font(drawing):
        drawing.styles.get("Standard").dxf.font = "arial.ttf"

    calls = _simulated_pair(tmp_path, monkeypatch, src, alter=changed_font)
    for tag in ("first", "repeat"):
        report = run_unified_acceptance(
            src, tier="delivery", driver_preference="opensource", run_native_delivery=True,
            plot_layouts=["Model"], delivery_output_dir=tmp_path / tag,
        )
        formal = report["checks_by_id"]["formal_dwg_pdf_delivery"]
        check = formal["evidence"]["checks"]["dxf_readback_equivalence"]
        assert report["status"] == check["status"] == "failed"
        assert "文字样式" in formal["summary_zh"]
        assert "ROUNDTRIP_TEXT_STYLE_CHANGED" in check["summary"]
        styles = check["edit_geometry_check"]["text_styles"]
        assert styles["changes"] == [{"style": "standard", "fields": ["font"]}]
        assert not (tmp_path / tag / "plate.dwg").exists()
    assert calls == ["dxf2dwg", "dwg2dxf"] * 2


def test_pdf_filter_does_not_hide_or_cache_nonplot_drift(tmp_path, monkeypatch):
    src = _plate(tmp_path)
    doc = ezdxf.readfile(src)
    doc.layers.add("检修辅助", plot=False)
    doc.modelspace().add_line((2, 2), (3, 3), dxfattribs={"layer": "检修辅助"})
    doc.saveas(src)

    def lose_plot_flag(drawing):
        drawing.layers.get("检修辅助").dxf.plot = 1

    calls = _simulated_pair(tmp_path, monkeypatch, src, alter=lose_plot_flag)
    for tag in ("cold", "warm"):
        report = plots.run_opensource_vector_delivery_verification(src, tmp_path / tag)
        assert report["checks"]["pdf_independent_replot_compare"]["status"] == "passed"
        assert report["status"] == "failed"
        check = report["checks"]["dxf_readback_equivalence"]
        assert "ROUNDTRIP_LAYER_STATE_CHANGED" in check["summary"]
        change, = check["layer_state_check"]["changes"]
        assert change["layer"] == "检修辅助" and change["fields"] == ["plottable"]
        assert not change["before"]["plottable"] and change["after"]["plottable"]
        assert not (tmp_path / tag / "plate.dwg").exists()
    assert calls == ["dxf2dwg", "dwg2dxf"] * 2


@pytest.mark.parametrize("route", ["native", "roundtrip"])
def test_private_audit_preserves_the_unrepaired_cached_drawing(tmp_path, route):
    src = _plate(tmp_path)
    doc = ezdxf.readfile(src)
    doc.modelspace()[0].dxf.linetype = "MISSING-CENTER"
    doc.saveas(src)
    original = src.read_bytes()
    with readonly_dxf_parse_scope():
        cached = read_dxf_readonly_cached(src)
        if route == "native":
            native_ops._validate_dxf_file(src)
        else:
            roundtrip.verify_dxf_structural_equivalence(src, src, before_doc=cached)
        assert cached.modelspace()[0].dxf.linetype == "MISSING-CENTER"
        assert src.read_bytes() == original


def test_wrong_preloaded_drawing_cannot_poison_repeated_roundtrips(tmp_path):
    src = _plate(tmp_path)
    other = tmp_path / "other.dxf"
    doc = ezdxf.readfile(src)
    doc.modelspace()[0].dxf.end = (180, 0, 0)
    doc.saveas(other)
    for hints in ({"after_doc": ezdxf.readfile(src)}, {}):
        result = roundtrip.verify_dxf_structural_equivalence(src, other, compare_edit_geometry=True, **hints)
        assert result.status == "failed"
        assert "ROUNDTRIP_EDIT_GEOMETRY_CHANGED" in {i.code for i in result.issues}


def test_roundtrip_rejects_drawing_as_output_and_midflight_change(tmp_path, monkeypatch):
    src = _plate(tmp_path)
    other = tmp_path / "second.dxf"
    original = src.read_bytes()
    other.write_bytes(original)
    for path in (src, other, tmp_path / "unrelated.dwg"):
        with pytest.raises(ValueError, match="JSON"):
            roundtrip.verify_dxf_structural_equivalence(src, other, output_report_path=path)
    assert src.read_bytes() == other.read_bytes() == original
    summarize = roundtrip._summarize_dxf_structure

    def change_after_read(path, *args, **kwargs):
        result = summarize(path, *args, **kwargs)
        if path == other:
            other.write_bytes(original + b"\n")
        return result

    monkeypatch.setattr(roundtrip, "_summarize_dxf_structure", change_after_read)
    report = tmp_path / "summary.json"
    with pytest.raises(ValueError, match="changed"):
        roundtrip.verify_dxf_structural_equivalence(src, other, output_report_path=report)
    assert not report.exists()


@pytest.mark.parametrize("limit", [float("nan"), float("inf"), -1.0])
def test_roundtrip_invalid_tolerance_cannot_disable_extent_check(tmp_path, limit):
    src = _plate(tmp_path)
    with pytest.raises(ValueError, match="tolerance"):
        roundtrip.verify_dxf_structural_equivalence(src, src, bbox_tolerance_mm=limit)


@pytest.mark.parametrize("kind,field,value", [
    ("TEXT", "rotation", 90), ("TEXT", "height", 9), ("TEXT", "width", 0.4),
    ("TEXT", "invisible", 1), ("LINE", "lineweight", 100),
    ("MTEXT", "width", 4), ("MTEXT", "rotation", 80), ("MTEXT", "attachment_point", 2),
    ("MTEXT", "line_spacing_factor", 1.5), ("MTEXT", "line_spacing_style", 2),
    ("LWPOLYLINE", "const_width", 5),
])
def test_layout_changes_within_fixed_extents_break_edit_equivalence(tmp_path, kind, field, value):
    src = _plate(tmp_path)
    doc = ezdxf.readfile(src)
    model = doc.modelspace()
    model.add_mtext(r"技术要求\P部件编号", dxfattribs={"insert": (55, 40), "width": 50, "char_height": 3.5})
    model.add_lwpolyline([(10, 0), (10, 5), (5, 5)], close=True)
    model.add_line((-200, -200), (200, 200))
    original = tmp_path / "frame.dxf"
    doc.saveas(original)
    setattr(model.query(kind).first.dxf, field, value)
    other = tmp_path / "changed.dxf"
    doc.saveas(other)
    result = roundtrip.verify_dxf_structural_equivalence(original, other, compare_edit_geometry=True)
    assert {i.code for i in result.issues} == {"ROUNDTRIP_EDIT_GEOMETRY_CHANGED"}


@pytest.mark.parametrize("source,readback", [
    (127.27668750000001, 127.2766875),
    (173.59718750000002, 173.5971875),
    (243.14890749999998, 243.1489075),
    (-241.14663249999998, -241.1466325),
])
@pytest.mark.parametrize("kind", ["LINE", "CIRCLE", "TEXT"])
def test_readback_at_six_decimal_midpoint_keeps_edit_geometry(tmp_path, kind, source, readback):
    # Coordinates observed after a DXF -> DWG -> DXF conversion. An adjacent
    # binary float is on the opposite side of the same decimal midpoint.
    assert round(source, 6) != round(readback, 6)
    paths = []
    for idx, v in enumerate((source, readback)):
        doc = ezdxf.new("R2018")
        model = doc.modelspace()
        if kind == "LINE":
            model.add_line((0, 0), (v, 5))
        elif kind == "CIRCLE":
            model.add_circle((2, 0), abs(v))
        else:
            model.add_text("10kV 进线", height=3.5, dxfattribs={"insert": (v, 0)})
        path = tmp_path / f"sample-{idx}.dxf"
        doc.saveas(path)
        paths.append(path)
    before = [sha256(path.read_bytes()).digest() for path in paths]
    report = roundtrip.verify_dxf_structural_equivalence(*paths, compare_edit_geometry=True)
    assert report.status == "passed", report.issues
    assert report.before_summary["edit_geometry_digest"] == report.after_summary["edit_geometry_digest"]
    assert [sha256(path.read_bytes()).digest() for path in paths] == before


@pytest.mark.parametrize("kind", ["LINE", "CIRCLE"])
@pytest.mark.parametrize("left,right", [
    (127.2766875 - 1e-9, 127.2766875 + 1e-9),
    (127.2766875, 127.2766885 + 1e-9),
    (0.499999e-6, 0.500001e-6),
    (1000000.1234565 - 3e-10, 1000000.1234565 + 3e-10),
])
def test_readback_preserves_distinct_six_decimal_cells(tmp_path, kind, left, right):
    assert round(left, 6) != round(right, 6)
    paths = []
    for idx, v in enumerate((left, right)):
        doc = ezdxf.new("R2018")
        m = doc.modelspace()
        if kind == "LINE":
            m.add_line((v, 2), (15, 10))
        else:
            m.add_circle((26, 23), v)
        path = tmp_path / f"geometry-{idx}.dxf"
        doc.saveas(path)
        paths.append(path)
    report = roundtrip.verify_dxf_structural_equivalence(*paths, compare_edit_geometry=True)
    assert report.status == "failed"
    assert "ROUNDTRIP_EDIT_GEOMETRY_CHANGED" in {i.code for i in report.issues}


@pytest.mark.parametrize("large", [False, True])
def test_delivery_cache_handles_six_decimal_midpoint(tmp_path, monkeypatch, large):
    src = _plate(tmp_path)
    doc = ezdxf.readfile(src)
    doc.modelspace()[0].dxf.end = (127.27668750000001, 0)
    doc.saveas(src)

    def convert_coordinate(other):
        other.modelspace()[0].dxf.end = (127.2766875, 0)

    _simulated_pair(tmp_path, monkeypatch, src, large=large, alter=convert_coordinate)
    result = plots.run_opensource_vector_delivery_verification(src, tmp_path / "delivery")
    assert result["status"] == "passed", result["checks"]
    check = result["checks"]["dxf_readback_equivalence"]["edit_geometry_check"]
    assert check["source_digest"] == check["readback_digest"]


def test_missing_mtext_width_matches_explicit_unbounded_width(tmp_path):
    src = _plate(tmp_path)
    doc = ezdxf.readfile(src)
    note = doc.modelspace().add_mtext("安装说明 ⌀20", dxfattribs={"insert": (5, 20)})
    doc.saveas(src)
    assert ezdxf.readfile(src).modelspace().query("MTEXT").first.dxf.width is None
    other = tmp_path / "zero.dxf"
    note.dxf.width = 0.0
    doc.saveas(other)
    assert roundtrip.verify_dxf_structural_equivalence(src, other, compare_edit_geometry=True).status == "passed"


def test_cached_structural_audit_matches_delivery_for_unicode_layer(tmp_path, monkeypatch):
    src = _plate(tmp_path)
    doc = ezdxf.readfile(src)
    doc.layers.get("PART").rename("安装轮廓")
    doc.modelspace().add_mtext("技术要求", dxfattribs={"insert": (55, 40), "width": 50, "char_height": 3.5})
    doc.saveas(src)
    _simulated_pair(tmp_path, monkeypatch, src)
    assert roundtrip.verify_dxf_structural_equivalence(src, src, compare_edit_geometry=True).status == "passed"
    result = plots.run_opensource_vector_delivery_verification(src, tmp_path / "delivery")
    assert result["status"] == "passed", result["checks"]


def test_unsaved_document_cannot_be_bound_to_a_different_disk_drawing(tmp_path, monkeypatch):
    src = _plate(tmp_path)
    monkeypatch.setattr(native_ops, "probe_dwg_converter_status", lambda **kw: {"export_ready": False})
    different = ezdxf.readfile(src)
    text = different.modelspace().query("TEXT").first
    text.dxf.text = "DN900"
    report = plots.run_opensource_vector_delivery_verification(src, tmp_path / "out", dxf_doc=different)
    pdf_path = report["bound_files"]["delivered_pdf"]["path"]
    printed = PdfReader(pdf_path).pages[0].extract_text()
    assert "DN150" in printed and "DN900" not in printed
    assert text.dxf.text == "DN900"


@pytest.mark.parametrize("changed", ["source", "pdf", "dwg", "readback", "replot"])
def test_midflight_replacement_cannot_produce_fresh_evidence(tmp_path, monkeypatch, changed):
    from cad_skill_core.cad_drivers import delivery_evidence

    src = _plate(tmp_path)
    _simulated_pair(tmp_path, monkeypatch, src)
    out = tmp_path / "delivery"
    compare = delivery_evidence.compare_pdf_pages_independent

    def replace_after_comparison(pdf, *args, **kwargs):
        result = compare(pdf, *args, **kwargs)
        target = {"source": src, "pdf": Path(pdf), "dwg": out / "plate.dwg", "replot": Path(args[0]),
                  "readback": out / ".opensource-delivery-work/reopen/readback.dxf"}[changed]
        assert target.is_file()
        with target.open("ab") as writer:
            writer.write(b"\n")
        return result

    monkeypatch.setattr(delivery_evidence, "compare_pdf_pages_independent", replace_after_comparison)
    with pytest.raises(ValueError, match="changed"):
        plots.run_opensource_vector_delivery_verification(src, out)
    assert not (out / "delivery-evidence.json").exists()


@pytest.mark.parametrize("changed", ["dwg", "readback", "converter"])
def test_cannot_bind_replacement_between_conversion_and_publication(tmp_path, monkeypatch, changed):
    src = _plate(tmp_path)
    _simulated_pair(tmp_path, monkeypatch, src)
    private_read = plots._private_drawing
    out = tmp_path / "delivery"

    def change_after_read(path):
        doc = private_read(path)
        if path.name == "readback.dxf":
            target = {
                "dwg": path.parent.parent / "dwg" / "exported.dwg",
                "readback": path,
                "converter": tmp_path / "dwg2dxf",
            }[changed]
            assert target.is_file()
            with target.open("ab") as writer:
                writer.write(b"\n")
        return doc

    monkeypatch.setattr(plots, "_private_drawing", change_after_read)
    with pytest.raises(ValueError, match="changed"):
        plots.run_opensource_vector_delivery_verification(src, out)
    assert not (out / "delivery-evidence.json").exists()
    assert not (out / "plate.dwg").exists()
    assert not plots._LIBREDWG_ROUNDTRIP_CACHE


def test_readback_probe_detects_noop_on_existing_entity(tmp_path, monkeypatch):
    from ezdxf.entities import Line

    src = _plate(tmp_path)
    _simulated_pair(tmp_path, monkeypatch, src)
    monkeypatch.setattr(Line, "translate", lambda self, *args: self)
    result = plots.run_opensource_vector_delivery_verification(src, tmp_path / "out")
    assert result["status"] == "failed"
    edit = result["checks"]["representative_object_editability"]
    assert edit["status"] == "failed" and not edit["probe"]["translated"]
    assert edit["probe"]["removed"] and edit["probe"]["original_unchanged"]


def test_probe_uses_real_paper_entity_when_model_layer_is_locked(tmp_path, monkeypatch):
    src = _plate(tmp_path)
    doc = ezdxf.readfile(src)
    doc.layers.get("PART").lock()
    layout = doc.layouts.new("详图")
    mark = layout.add_lwpolyline([(4, 0), (4, 3), (0, 3)], close=True)
    doc.saveas(src)
    _simulated_pair(tmp_path, monkeypatch, src)
    report = plots.run_opensource_vector_delivery_verification(src, tmp_path / "out")
    edit = report["checks"]["representative_object_editability"]
    assert edit["status"] == "passed" and edit["probe"]["layout"] == "详图"
    assert edit["probe"]["handle"] == mark.dxf.handle


def test_locked_only_drawing_needs_editability_confirmation(tmp_path, monkeypatch):
    src = _plate(tmp_path)
    doc = ezdxf.readfile(src)
    doc.layers.get("PART").lock()
    doc.saveas(src)
    _simulated_pair(tmp_path, monkeypatch, src)
    result = plots.run_opensource_vector_delivery_verification(src, tmp_path / "out")
    assert result["status"] == "pending_confirmation"
    edit = result["checks"]["representative_object_editability"]
    assert edit["status"] == "pending_confirmation"
    assert edit["missing_evidence"] and edit["probe"] is None
