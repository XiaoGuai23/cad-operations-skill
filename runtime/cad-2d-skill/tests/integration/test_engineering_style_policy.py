"""Exercise style policy at the public entry points, without calling a desktop CAD."""

from __future__ import annotations

import json
from types import SimpleNamespace

import ezdxf
import pytest

from cad_skill_core import cad_cn, cli, pipeline
from cad_skill_core.cad_drivers import delivery_evidence, native_ops
from cad_skill_core.delivery_copy import check_drawing_style, delivery_copy
from cad_skill_core.dxf_metadata import save_dxf
from cad_skill_core.inspection import unified_acceptance
from tests.helpers import copy_example


@pytest.fixture(autouse=True)
def _no_desktop(monkeypatch):
    monkeypatch.setenv("CAD_ALLOW_NATIVE", "0")
    monkeypatch.setenv("CAD_DISABLE_USER_TOOLS", "1")

    def unexpected(*args, **kwargs):
        pytest.fail("An engineering policy check attempted desktop CAD discovery or execution")

    monkeypatch.setattr(pipeline, "execute_autocad", unexpected)
    monkeypatch.setattr(delivery_evidence, "select_preferred_installation", unexpected)


_SHEET = [(0, 0), (120, 0), (120, 90), (0, 90)]


def _drawing():
    doc = ezdxf.new("R2018", setup=True)
    doc.units = 4
    return doc


def _image(doc, layout):
    ref = doc.add_image_def(filename="not-loaded.png", size_in_pixel=(120, 90))
    layout.add_image(ref, insert=(0, 0), size_in_units=(120, 90))


def _cli(capsys, *args, expected):
    result = cli.main([*map(str, args), "--json"])
    captured = capsys.readouterr()
    assert result == expected, captured.out[-900:] + captured.err
    return json.loads(captured.out)


def _cad_cn(source, output, *, generated=False, dwg=False, presentation=None):
    return cad_cn.run(SimpleNamespace(
        input=source, out=output, generated=generated, dwg=dwg, presentation=presentation,
        frame=None, minimum=0, require=[], dimension_baseline=None, expect_sections=None,
    ))


def test_cli_requires_explicit_presentation_for_copy_and_acceptance(tmp_path, capsys):
    doc = _drawing()
    msp = doc.modelspace()
    msp.add_lwpolyline(_SHEET, close=True)
    msp.add_text("彩平图", height=3, dxfattribs={"insert": (8, 15)})
    fill = msp.add_hatch(color=256)
    fill.paths.add_polyline_path(_SHEET, is_closed=True)
    fill.rgb = (255, 255, 255)
    path = tmp_path / "彩平图.dxf"
    doc.saveas(path)
    original = path.read_bytes()

    checked = _cli(capsys, "check-drawing-style", path, expected=1)
    assert checked["mode"] == "engineering"
    assert {"TRUE_COLOR_OVERRIDE", "SHEET_BACKGROUND"} <= {i["code"] for i in checked["issues"]}
    out = tmp_path / "refused"
    failed = _cli(capsys, "clean-copy", path, "--out", out, expected=1)
    assert not failed["verified"] and not out.exists()
    rejected = _cli(capsys, "acceptance", path, "--tier", "light", expected=1)
    native = next(row for row in rejected["checks"] if row["id"] == "native_editability")
    assert native["status"] == "failed" and "engineering_style" in native["missing_evidence"]
    assert not rejected["delivery_allowed"]

    review = _cli(capsys, "acceptance", path, "--presentation", "彩平图", "--tier", "light", expected=0)
    assert review["workflow"]["inspection"]["engineering_style"]["presentation"] == "彩平图"
    assert not review["delivery_allowed"]
    allowed = _cli(capsys, "clean-copy", path, "--out", out, "--presentation", "彩平图", expected=0)
    assert allowed["verified"] and not allowed["delivery_allowed"]
    assert allowed["engineering_style"]["presentation"] == "彩平图"
    assert ezdxf.readfile(allowed["output_path"]).modelspace().query("HATCH").first.rgb == (255, 255, 255)
    assert path.read_bytes() == original
    # No permission can carry over to a later request for the same bytes.
    assert check_drawing_style(path)["status"] == "failed"


@pytest.mark.parametrize("case,code", [
    ("dimension_image", "NON_EDITABLE_REFERENCE"),
    ("paper_image", "NON_EDITABLE_REFERENCE"),
    ("single_block", "SHEET_AS_BLOCK"),
    ("hidden", "HIDDEN_SUBJECT"),
    ("site", "SITE_LAYER_MIX"),
])
def test_presentation_never_waives_editability_or_site_separation(tmp_path, case, code):
    doc = _drawing()
    msp = doc.modelspace()
    if case == "single_block":
        block = doc.blocks.new("ALL_CONTENT")
        for y in range(48):
            block.add_line((0, y), (120, y))
        block.add_text("Part", height=3)
        msp.add_blockref(block.name, (0, 0))
        msp.add_line((45, 40), (45.1, 40))  # A token line does not make the rest directly editable.
    elif case == "hidden":
        doc.layers.add("subject").off()
        msp.add_circle((60, 45), 20, dxfattribs={"layer": "subject"})
    elif case == "site":
        doc.layers.add("BUILDING")
        msp.add_lwpolyline(_SHEET, close=True, dxfattribs={"layer": "BUILDING"})
        msp.add_text("Office", height=3)  # Still mixed on layer zero.
    else:
        msp.add_lwpolyline(_SHEET, close=True)
        if case == "dimension_image":
            dim = msp.add_linear_dim(base=(0, -5), p1=(0, 0), p2=(120, 0))
            dim.render()
            _image(doc, dim.dimension.get_geometry_block())
        else:
            block = doc.blocks.new("COVER")
            _image(doc, block)
            doc.layout().add_blockref(block.name, (0, 0))
    source = tmp_path / f"{case}.dxf"
    save_dxf(doc, source)
    style = check_drawing_style(source, presentation="汇报展板")
    assert code in {item["code"] for item in style["issues"]}
    result = delivery_copy(source, tmp_path / "copy", presentation="汇报展板")
    assert result["status"] == "failed" and not (tmp_path / "copy").exists()


def test_ignore_islands_is_full_sheet_and_blocks_formal_verification_before_cad(tmp_path, monkeypatch):
    doc = _drawing()
    msp = doc.modelspace()
    msp.add_lwpolyline(_SHEET, close=True)
    fill = msp.add_hatch(color=256)
    fill.dxf.hatch_style = 2
    fill.paths.add_polyline_path(_SHEET, is_closed=True, flags=1)
    fill.paths.add_polyline_path([(3, 3), (117, 3), (117, 87), (3, 87)], is_closed=True, flags=0)
    source = tmp_path / "sheet.dxf"
    save_dxf(doc, source)
    style = check_drawing_style(source)
    assert style["layouts"]["Model"]["solid_coverage"] == pytest.approx(1.0)
    assert "SHEET_BACKGROUND" in {item["code"] for item in style["issues"]}

    def forbidden_conversion(*args, **kwargs):
        pytest.fail("Conversion should not start before the source passes the style gate")

    monkeypatch.setattr(unified_acceptance, "run_formal_delivery_verification", forbidden_conversion)
    acceptance = unified_acceptance.run_unified_acceptance(source, tier="delivery", run_native_delivery=True)
    assert acceptance["status"] == "failed" and not acceptance["delivery_allowed"]
    assert acceptance["checks_by_id"]["native_editability"]["status"] == "failed"
    for driver in ("autocad", "opensource"):
        out = tmp_path / driver
        with pytest.raises(ValueError):
            delivery_evidence.run_formal_delivery_verification(source, output_dir=out, driver_preference=driver)
        assert not list(out.glob("*.dwg")) and not list(out.glob("*.pdf"))


@pytest.mark.parametrize("content", ["empty", "text"])
def test_check_and_copy_consistently_block_no_native_subject(tmp_path, content):
    doc = _drawing()
    if content == "text":
        doc.modelspace().add_text("轴承装配图")
    source = tmp_path / "empty.dxf"
    save_dxf(doc, source)
    output = tmp_path / "copy"
    report = delivery_copy(source, output)
    for style in (check_drawing_style(source), report["engineering_style"]):
        assert style["status"] == "failed"
        assert "NATIVE_GEOMETRY_REQUIRED" in {i["code"] for i in style["issues"]}
    assert not output.exists() and not report["delivery_allowed"]


@pytest.mark.parametrize("encoding", ["gbk", "cp1252", "utf-8"])
def test_cad_cn_utf8_json_does_not_change_the_host_stream(monkeypatch, encoding):
    import io

    data = io.BytesIO()
    stream = io.TextIOWrapper(data, encoding=encoding)
    report = {"status": "checked", "file": "中文目录/齿轮.dxf", "dimension": "Φ32±0.01"}
    monkeypatch.setattr(cad_cn.sys, "stdout", stream)
    monkeypatch.setattr(cad_cn.sys, "argv", ["cad-cn", "齿轮.dxf"])
    monkeypatch.setattr(cad_cn, "run", lambda args: report)
    assert cad_cn.main() == 0
    stream.flush()
    assert json.loads(data.getvalue().decode("utf-8")) == report
    assert stream.encoding == encoding


def test_generated_cad_cn_normalizes_fixed_index_color_on_default_layer(tmp_path):
    doc = _drawing()
    doc.modelspace().add_line((1, 2), (100, 60), dxfattribs={"color": 1})
    source = tmp_path / "line.dxf"
    save_dxf(doc, source)
    out = tmp_path / "out"
    report = _cad_cn(source, out, generated=True)
    assert report["status"] != "blocked", report["errors"]
    assert ezdxf.readfile(out / "sheet.dxf").modelspace()[0].dxf.color == 256
    assert ezdxf.readfile(source).modelspace()[0].dxf.color == 1


@pytest.mark.parametrize("purpose", [None, "景观效果图"])
def test_site_normalization_retains_presentation_color_only_on_request(tmp_path, purpose):
    doc = _drawing()
    doc.layers.add("BUILDING")
    msp = doc.modelspace()
    msp.add_line((0, 0), (120, 90), dxfattribs={"layer": "BUILDING"}).rgb = (25, 80, 99)
    msp.add_text("Office", height=3, dxfattribs={"insert": (3, 20)})
    source = tmp_path / "site.dxf"
    save_dxf(doc, source)
    out = tmp_path / "out"
    report = _cad_cn(source, out, generated=True, presentation=purpose)
    assert report["status"] != "blocked", report["errors"]
    final = ezdxf.readfile(out / "sheet.dxf")
    assert [e.dxf.layer for e in final.modelspace()] == ["建筑", "文字"]
    assert final.modelspace()[0].rgb == ((25, 80, 99) if purpose else None)


def test_pipeline_records_presentation_and_does_not_grant_formal_release(tmp_path):
    task = copy_example("simple-flange", tmp_path)
    result = pipeline.run_task(task, pipeline.PipelineOptions(presentation="汇报展板"))
    assert result.dxf_path and result.workflow
    style = result.workflow["inspection"]["engineering_style"]
    assert style["status"] == "passed" and style["presentation"] == "汇报展板"
    assert not result.model_dump()["delivery_allowed"]
    with pytest.raises(ValueError):
        pipeline.PipelineOptions(presentation="all")


def test_dwg_readback_rechecks_actual_content_before_cad_cn_publication(tmp_path, monkeypatch):
    doc = _drawing()
    doc.modelspace().add_lwpolyline(_SHEET, close=True)
    source = tmp_path / "base.dxf"
    save_dxf(doc, source)
    original = source.read_bytes()
    payload = b"AC1032" + bytes(506)

    def encode(candidate, folder, **options):
        assert options["libredwg_only"] and candidate.is_file()
        folder.mkdir(parents=True, exist_ok=True)
        dwg = folder / "test.dwg"
        dwg.write_bytes(payload)
        return {"status": "succeeded", "dwg_path": str(dwg), "readback_engine_id": "libredwg-alt"}

    def decode(dwg, folder, **options):
        assert options["libredwg_only"] and dwg.read_bytes() == payload
        folder.mkdir(parents=True, exist_ok=True)
        reopened = ezdxf.readfile(source)
        _image(reopened, reopened.layout())
        result = folder / "actual.dxf"
        save_dxf(reopened, result)
        return {"status": "succeeded", "dxf_path": str(result)}

    monkeypatch.setattr(cad_cn, "convert_dxf_to_dwg_verified", encode)
    monkeypatch.setattr(cad_cn, "convert_dwg_to_dxf_verified", decode)
    out = tmp_path / "output"
    result = _cad_cn(source, out, dwg=True, presentation="汇报展板")
    assert result["status"] == "blocked"
    before = result["workflow"]["inspection"]["engineering_style"]
    after = result["readback"]["engineering_style"]
    assert before["status"] == "passed" and after["status"] == "failed"
    assert "NON_EDITABLE_REFERENCE" in {item["code"] for item in after["issues"]}
    assert not (out / "sheet.dwg").exists() and source.read_bytes() == original

    monkeypatch.setattr(native_ops, "convert_dwg_to_dxf_verified", decode)
    imported = tmp_path / "incoming.dwg"
    imported.write_bytes(payload)
    assert check_drawing_style(imported)["status"] == "failed"


def test_formal_evidence_records_both_style_reports_with_simulated_dwg_pair(tmp_path, monkeypatch):
    from tests.unit.cad_drivers.test_delivery_readback_integrity import _plate, _simulated_pair

    source = _plate(tmp_path)
    calls = _simulated_pair(tmp_path, monkeypatch, source)
    result = delivery_evidence.run_formal_delivery_verification(
        source, output_dir=tmp_path / "out", driver_preference="opensource", presentation="彩平图",
    )
    assert calls == ["dxf2dwg", "dwg2dxf"]
    assert result["status"] == "passed"
    for stage in ("source", "readback"):
        style = result["engineering_style"][stage]
        assert style["status"] == "passed" and style["presentation"] == "彩平图"
        assert style["entity_types"]["LINE"] == 1


@pytest.mark.parametrize("paint,expected", [
    ("pattern_background", {"TRUE_COLOR_OVERRIDE", "SHEET_BACKGROUND"}),
    ("gradient", {"TRUE_COLOR_OVERRIDE"}),
    ("wide_line", {"SHEET_BACKGROUND"}),
])
def test_real_frame_bounds_colored_hatches_and_wide_polylines(tmp_path, paint, expected):
    doc = _drawing()
    doc.layers.add("图框", color=7)
    msp = doc.modelspace()
    msp.add_lwpolyline(_SHEET, close=True, dxfattribs={"layer": "图框"})
    msp.add_circle((60, 45), 10)
    if paint == "wide_line":
        stroke = msp.add_lwpolyline([(0, 45), (120, 45)], dxfattribs={"const_width": 90})
    else:
        hatch = msp.add_hatch(color=256)
        if paint == "pattern_background":
            hatch.paths.add_polyline_path(_SHEET, is_closed=True)
            hatch.set_pattern_fill("ANSI31", color=256)
            hatch.bgcolor = (255, 255, 255)
        else:
            hatch.paths.add_polyline_path([(2, 2), (9, 2), (9, 8), (2, 8)], is_closed=True)
            hatch.set_gradient(color1=(220, 15, 60), color2=(50, 125, 225))
    source = tmp_path / "framed.dxf"
    save_dxf(doc, source)
    checked = check_drawing_style(source)
    assert expected <= {item["code"] for item in checked["issues"]}
    assert check_drawing_style(source, presentation="彩平图")["status"] == "passed"
    if paint == "wide_line":
        # Compare against the same frame. A normal stroke is not a sheet background.
        stroke.dxf.const_width = 0.5
        save_dxf(doc, source)
        assert check_drawing_style(source)["status"] == "passed"
