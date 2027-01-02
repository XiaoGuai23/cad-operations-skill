"""Chinese sheet regressions. All inputs are synthetic and no desktop driver is used."""
from hashlib import sha256
from pathlib import Path
import runpy
from types import SimpleNamespace

import ezdxf
import pytest

from cad_skill_core import cad_cn
from cad_skill_core.cad_drivers import native_ops, vector_pdf_delivery as plots
from cad_skill_core.cad_drivers._libredwg_bylayer import supported
from cad_skill_core.cad_drivers.bylayer import ByLayerSelection
from cad_skill_core.inspection.sheet_integrity import (
    DIM_COLORS, LAYERS, follows_layer, inspect_sheet_integrity, plotted_texts,
)
from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance


def _sheet():
    doc = ezdxf.new("R2018", units=4)
    doc.styles.add("CN", font="arial.ttf")
    for role in LAYERS:
        doc.layers.add(role, color=5)
    doc.layers.add("project", color=6)
    doc.dimstyles.add("DIM", dxfattribs={
        "dimtxsty": "CN", "dimtxt": 3.5, "dimasz": 2.5, "dimtad": 1,
        "dimzin": 8, "dimdec": 2, "dimdsep": 46, "dimclrd": 4, "dimclre": 5, "dimclrt": 3,
    })
    doc.header["$CLAYER"] = "OUTLINE"
    doc.header["$CECOLOR"] = 5
    msp = doc.modelspace()
    line = msp.add_line((0, 0), (120, 0), dxfattribs={"layer": "OUTLINE", "color": 1})
    line.rgb = (0, 0, 255)
    msp.add_line((60, -4), (60, 70), dxfattribs={"layer": "CENTER", "linetype": "CONTINUOUS"})
    msp.add_line((32, 0), (32, 60), dxfattribs={"layer": "HIDDEN"})
    dim = msp.add_linear_dim(base=(0, -12), p1=(0, 0), p2=(120, 0), text="<>",
                             dimstyle="DIM", dxfattribs={"layer": "DIM"})
    dim.render()
    return doc


def _check(src, out, **options):
    args = {"generated": True, "frame": None, "dwg": False, "minimum": 1, "require": []}
    args.update(options)
    return cad_cn.run(SimpleNamespace(input=src, out=out, **args))


def _light(src):
    report = run_unified_acceptance(src, tier="light", driver_preference="opensource", run_native_delivery=False)
    return report["checks_by_id"]["geometry_and_dimension_truth"]


def test_offline_probe_uses_the_same_runtime():
    path = Path(__file__).resolve().parents[4] / "scripts/windows_bundle/overlay/scripts/cad_cn.py"
    script = runpy.run_path(str(path))
    assert script["run"] is cad_cn.run and script["LAYERS"] is LAYERS


def test_generation_fixes_layers_and_linetypes_but_leaves_source_and_project_layers(tmp_path):
    doc = _sheet()
    doc.modelspace().add_line((2, 6), (22, 16), dxfattribs={"layer": "project", "color": 4})
    src = tmp_path / "source.dxf"
    doc.saveas(src)
    original = src.read_bytes()
    result = _check(src, tmp_path / "check")
    assert not result["errors"]
    assert result["drawing_time_plan"]["inputs"]["dimensions"] == 1
    assert src.read_bytes() == original
    clean = ezdxf.readfile(tmp_path / "check/sheet.dxf")
    assert clean.modelspace().query("DIMENSION").first.dxf.get("actual_measurement") == pytest.approx(120)
    assert all(clean.layers.get(name).color == color for name, color in LAYERS.values())
    assert all(role not in clean.layers for role in LAYERS)
    for name, ltype in (("中心线", "CENTER"), ("虚线", "HIDDEN")):
        assert clean.layers.get(name).dxf.linetype.upper() == ltype
        assert clean.linetypes.get(ltype).simplified_line_pattern()
    for e in clean.modelspace():
        if e.dxf.layer == "project":
            # --generated is explicitly a template-free NEW drawing. Keep
            # the custom layer's ACI, make its new line follow that layer.
            assert e.dxf.color == 256 and e.rgb is None
            assert ezdxf.readfile(src).modelspace().query('LINE[layer=="project"]').first.dxf.color == 4
        else:
            assert not cad_cn.locked(e)
            assert e.dxf.linetype.upper() == "BYLAYER"
    assert clean.layers.get("project").color == 6
    assert clean.header["$CLAYER"] == "粗实线"
    assert clean.header["$CECOLOR"] == 256
    assert not inspect_sheet_integrity(clean)[0]
    clean.layers.get("中心线").dxf.linetype = "CONTINUOUS"
    bad = tmp_path / "continuous.dxf"
    clean.saveas(bad)
    assert _light(bad)["status"] == "failed"
    assert _check(bad, tmp_path / "inspect", generated=False)["status"] == "blocked"
    clean.layers.get("中心线").color = 4  # custom template, not the default standard
    assert not inspect_sheet_integrity(clean)[0]


@pytest.mark.parametrize("field", ["dimpost", "dimapost"])
@pytest.mark.parametrize("override", [True, False])
def test_corrupt_dimension_format_is_caught_despite_clean_display_cache(tmp_path, field, override):
    doc = _sheet()
    dim = doc.modelspace().query("DIMENSION")[0]
    settings = {field: "??<>"}
    if field == "dimapost":
        settings["dimalt"] = 1
    if override:
        style = dim.override()
        for key, value in settings.items():
            style[key] = value
        style.commit()
    else:
        # ezdxf 1.4.4 omits groups 3/4 when writing a R2007+ style.
        # Build a genuine legacy table entry, then test the Unicode upgrade.
        doc.dxfversion = ezdxf.DXF2004
        doc.dimstyles.get("DIM").update_dxf_attribs(settings)
    assert [t.plain_text() for t in dim.get_geometry_block().query("MTEXT TEXT")] == ["120"]
    src = tmp_path / "cached.dxf"
    doc.saveas(src)
    assert dict(cad_cn.dimension_formats(ezdxf.readfile(src).modelspace().query("DIMENSION")[0]))[field.upper()] == "??<>"
    result = _check(src, tmp_path / "check")
    assert result["status"] == "blocked"
    assert any(field.upper() in message for message in result["errors"])
    assert not (tmp_path / "check/sheet.dxf").exists()
    assert _light(src)["status"] == "failed"


@pytest.mark.parametrize("kind", ["TEXT", "MTEXT"])
@pytest.mark.parametrize("value", ["孔??", "孔\ufffd", r"孔\U+003F\U+003F"])
def test_broken_layout_text_is_not_confused_with_a_question(kind, value):
    doc = ezdxf.new("R2018")
    space = doc.layout()
    add = space.add_text if kind == "TEXT" else space.add_mtext
    add("孔径是多少?")
    assert inspect_sheet_integrity(doc) == ([], [])
    add(value)
    faults, _ = inspect_sheet_integrity(doc)
    assert len(faults) == 1 and faults[0]["code"] == "DAMAGED_SHEET_TEXT"
    assert faults[0]["layout"] == space.name


def test_required_strings_must_be_placed_and_plottable(tmp_path):
    doc = _sheet()
    block = doc.blocks.new("LIBRARY")
    block.add_text("未插入的块")
    doc.layers.add("NO_PLOT", plot=False)
    doc.modelspace().add_text("辅助字", dxfattribs={"layer": "NO_PLOT"})
    doc.modelspace().add_text("%%c20")
    doc.modelspace().add_mtext(r"{\C1;%%c30}")
    src = tmp_path / "source.dxf"
    doc.saveas(src)
    attempted = _check(src, tmp_path / "check", require=["未插入的块", "辅助字", "Ø20"])
    assert attempted["status"] == "blocked"
    assert sum("找不到要求的原文" in err for err in attempted["errors"]) == 3
    doc.modelspace().add_blockref("LIBRARY", (0, 0))
    assert {"未插入的块", "⌀20", "⌀30"} <= set(plotted_texts(doc))


@pytest.mark.parametrize("kind", ["frame", "pdf", "image", "nested"])
def test_printed_border_and_scan_do_not_prove_reconstruction(tmp_path, kind, monkeypatch):
    doc = ezdxf.new("R2018", units=4)
    doc.layers.add("FRAME")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True, dxfattribs={"layer": "FRAME"})
    msp.add_text("PLATE 01").set_placement((320, 18))
    if kind == "pdf":
        msp.add_underlay(doc.add_underlay_def("scan.pdf", fmt="pdf", name="1"))
    if kind in {"image", "nested"}:
        owner = msp
        if kind == "nested":
            owner = doc.blocks.new("view")
            msp.add_blockref("view", (5, 5))
        owner.add_image(doc.add_image_def("scan.png", (100, 60)), (20, 20), (200, 120))
    src = tmp_path / "input.dxf"
    doc.saveas(src)
    monkeypatch.setattr(cad_cn, "convert_dxf_to_dwg_verified", lambda *_a, **_k: pytest.fail("conversion started"))
    result = _check(src, tmp_path / "out", minimum=0, dwg=True)
    assert result["status"] == "blocked"
    assert not result["drawing"]["native_editability"]["passed"]
    assert not (tmp_path / "out/sheet.dxf").exists()
    assert not (tmp_path / "out/sheet.dwg").exists()


def test_dimension_style_template_survives_legacy_upgrade(tmp_path):
    doc = _sheet()
    doc.dxfversion = ezdxf.DXF2004
    doc.dimstyles.get("DIM").dxf.dimpost = "<> mm"
    doc.modelspace().query("DIMENSION")[0].render()
    src = tmp_path / "legacy.dxf"
    doc.saveas(src)
    output = tmp_path / "out"
    result = _check(src, output)
    assert not result["errors"]
    saved = ezdxf.readfile(output / "sheet.dxf")
    assert saved.dxfversion >= ezdxf.DXF2007
    assert saved.dimstyles.get("DIM").dxf.dimpost == "<> mm"
    dimension = saved.modelspace().query("DIMENSION")[0]
    dimension.render()
    assert "120 mm" in [e.plain_text() for e in dimension.get_geometry_block().query("TEXT MTEXT")]


@pytest.mark.parametrize("mutation", ["same", "missing", "extra", "moved", "layout", "kind"])
def test_dimension_baseline_counts_each_definition_in_its_own_layout(tmp_path, mutation):
    doc = _sheet()
    reference = tmp_path / "accepted.dxf"
    doc.saveas(reference)
    approved = ezdxf.readfile(reference)
    model = doc.modelspace()
    dim = model.query("DIMENSION")[0]
    if mutation == "missing":
        model.delete_entity(dim)
    elif mutation == "extra":
        model.add_linear_dim(base=(0, -12), p1=(0, 0), p2=(120, 0), dimstyle="DIM").render()
    elif mutation == "moved":
        dim.dxf.defpoint = dim.dxf.defpoint + ezdxf.math.Vec3(0, -2, 0)
    elif mutation == "layout":
        model.move_to_layout(dim, doc.layout())
    elif mutation == "kind":
        dim.dxf.dimtype = 33
    errors = []
    assert cad_cn.compare_dimensions(doc, approved, errors) == 1
    assert bool(errors) == (mutation != "same")
    src = tmp_path / "drawing.dxf"
    doc.saveas(src)
    result = _check(src, tmp_path / "out", minimum=None, dimension_baseline=reference)
    assert result["dimension_baseline"]["checked_dimensions"] == 1
    assert not any("未提供尺寸" in message for message in result["pending"])
    assert (result["status"] == "blocked") == (mutation != "same")


@pytest.mark.parametrize("fixed", [False, True])
def test_stale_dimension_is_blocked_before_export(tmp_path, fixed):
    doc = _sheet()
    dim = doc.modelspace().query("DIMENSION")[0]
    if fixed:
        dim.dxf.text = "100"
    else:
        dim.dxf.defpoint3 = (110, 0, 0)
    src = tmp_path / "stale.dxf"
    doc.saveas(src)
    result = _check(src, tmp_path / "checked")
    assert result["status"] == "blocked" and not (tmp_path / "checked/sheet.dxf").exists()
    assert any("120" in msg for msg in result["errors"])


@pytest.mark.parametrize("line_layer", ["DIM", "0", "project"])
def test_cross_layer_fragments_are_not_validated_by_a_native_dimension_elsewhere(tmp_path, line_layer):
    doc = _sheet()
    msp = doc.modelspace()
    msp.add_text("70", height=3.5, dxfattribs={"layer": "TEXT"}).set_placement((159, 70))
    msp.add_line((158, 36), (158, 106), dxfattribs={"layer": line_layer})
    assert inspect_sheet_integrity(doc) == ([], [])  # A nearby label alone is insufficient.
    for start, end in [((158, 36), (156, 39)), ((158, 106), (156, 103))]:
        msp.add_line(start, end, dxfattribs={"layer": line_layer})
    src = tmp_path / "mixed.dxf"
    doc.saveas(src)
    assert inspect_sheet_integrity(doc)[0][0]["code"] == "DETACHED_DIMENSION_LABEL"
    assert _check(src, tmp_path / "result", minimum=1)["status"] == "blocked"
    assert _light(src)["status"] == "failed"


def _frame(tmp_path):
    doc = ezdxf.new("R2018", units=4)
    paper = doc.layout()
    paper.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
    paper.add_viewport(center=(210, 160), size=(380, 240), view_center_point=(100, 80), view_height=240, status=2)
    path = tmp_path / "template.dxf"
    doc.saveas(path)
    drawing = ezdxf.readfile(path)
    drawing.modelspace().add_circle((100, 80), 20)
    return path, drawing


@pytest.mark.parametrize("field,value", [
    ("view_center_point", (10000, 10000)), ("view_height", 480),
    ("view_twist_angle", 45), ("status", 0), ("view_target_point", (1200, 0, 0)),
])
def test_template_viewport_cannot_silently_change(tmp_path, field, value):
    template, doc = _frame(tmp_path)
    viewport = doc.layout().query("VIEWPORT")[0]
    viewport.dxf.set(field, value)
    src = tmp_path / "moved.dxf"
    doc.saveas(src)
    result = _check(src, tmp_path / "check", generated=False, minimum=0, frame=template)
    assert any("视口" in message for message in result["errors"])


@pytest.mark.parametrize("visibility", ["inside", "outside", "partial", "frozen", "empty", "off", "window"])
def test_geometry_must_reach_the_plot_even_when_the_viewport_matches(tmp_path, visibility):
    template, doc = _frame(tmp_path)
    circle = doc.modelspace().query("CIRCLE")[0]
    if visibility == "empty":
        doc.modelspace().delete_entity(circle)
        doc.layout().add_text("A-01").set_placement((380, 22))
    elif visibility == "outside":
        circle.dxf.center = (10000, 10000)
    elif visibility == "partial":
        circle.dxf.center = (100, 195)
    if visibility in {"frozen", "off", "window"}:
        source = ezdxf.readfile(template)
        for drawing in (doc, source):
            viewport = drawing.layout().query("VIEWPORT")[0]
            if visibility == "off":
                viewport.dxf.status = 0
            elif visibility == "frozen":
                drawing.layers.add("PART")
                viewport.freeze("PART")
            else:
                drawing.layout().set_plot_window((500, 500), (600, 600))
        if visibility == "frozen":
            circle.dxf.layer = "PART"
        source.saveas(template)
    src = tmp_path / "drawing.dxf"
    doc.saveas(src)
    result = _check(src, tmp_path / "out", generated=False, frame=template, minimum=0)
    assert result["status"] == {"inside": "checked", "partial": "review"}.get(visibility, "blocked"), result


@pytest.mark.parametrize("representation", ["polyline", "lines", "insert"])
def test_template_border_is_not_doubled(tmp_path, representation):
    frame, doc = _frame(tmp_path)
    paper = doc.layout()
    paper.add_lwpolyline([(230, 8), (410, 8), (410, 64), (230, 64)], close=True)
    errors = []
    cad_cn.frame_check(doc, ezdxf.readfile(frame), errors)
    assert not errors
    points = [(3, 3), (417, 3), (417, 294), (3, 294)]
    if representation == "polyline":
        paper.add_lwpolyline(points, close=True)
    elif representation == "lines":
        for a, b in zip(points, points[1:] + points[:1]):
            paper.add_line(a, b)
    else:
        doc.blocks.new("BORDER").add_lwpolyline(points, close=True)
        paper.add_blockref("BORDER", (0, 0))
    cad_cn.frame_check(doc, ezdxf.readfile(frame), errors)
    assert any("重叠" in message for message in errors)


def test_explicit_color_selection_preserves_fixed_template_exceptions():
    doc = _sheet()
    doc.header["$DIMCLRD"] = 256
    doc.dimstyles.get("DIM").dxf.dimclrt = 256
    requested = ByLayerSelection.from_drawing(doc)
    assert requested.header == ("DIMCLRD",)
    assert requested.styles == {"DIM": ("DIMCLRT",)}
    doc.dimstyles.get("DIM").dxf.dimclrt = -1073741568
    requested.verify_readback(doc)
    doc.header["$DIMCLRD"] = 0
    with pytest.raises(ValueError, match="DIMCLRD"):
        requested.verify_readback(doc)


@pytest.mark.parametrize("lost", ["CECOLOR", "DIMCLRD", "DIMCLRE", "DIMCLRT"])
def test_direct_export_blocks_lost_bylayer_before_publication(tmp_path, monkeypatch, lost):
    doc = _sheet()
    cad_cn.normalize(doc, [], [])
    src = tmp_path / "source.dxf"
    doc.saveas(src)
    original = src.read_bytes()

    def stage(source, folder, **options):
        p = folder / "stage.dwg"
        p.write_bytes(b"AC1032" + bytes(256))
        return {"status": "succeeded", "driver_id": "libredwg", "dwg_path": str(p)}

    def readback(dwg, folder, **options):
        after = ezdxf.readfile(src)
        if lost == "CECOLOR":
            after.header["$CECOLOR"] = 0
        else:
            after.dimstyles.get("DIM").dxf.set(lost.lower(), 0)
        folder.mkdir()
        after.saveas(folder / "roundtrip.dxf")
        return {"status": "succeeded", "dxf_path": str(folder / "roundtrip.dxf")}

    monkeypatch.setattr(native_ops, "_write_dwg_candidate", stage)
    monkeypatch.setattr(native_ops, "convert_dwg_to_dxf_verified", readback)
    out = tmp_path / "out"
    result = native_ops.convert_dxf_to_dwg_verified(src, out)
    assert result["status"] == "failed" and result["error_code"] == "verification-failed"
    assert lost in result["message_zh"]
    assert src.read_bytes() == original and not list(out.glob("*.dwg"))


@pytest.fixture
def bundled_tools(monkeypatch):
    writer = native_ops._find_libredwg_cli("dxf2dwg")
    reader = native_ops._find_libredwg_cli("dwg2dxf")
    if not writer or not reader or reader.parent != writer.parent or not supported(writer):
        pytest.skip("Requires the pinned Win64 LibreDWG writer and reader")
    monkeypatch.setattr(native_ops, "execute_native_cad_job", lambda *args, **kwargs: pytest.fail("native CAD"))
    monkeypatch.setattr(plots, "_LIBREDWG_ROUNDTRIP_CACHE", {})


def test_delivery_and_chinese_command_reopen_identical_checked_bytes(tmp_path, bundled_tools):
    src = tmp_path / "source.dxf"
    doc = _sheet()
    doc.layers.add("NoPlot", color=4, plot=False)
    doc.saveas(src)
    cn = tmp_path / "cn"
    result = _check(src, cn, dwg=True)
    assert not result["errors"]
    assert result["readback_dwg_sha256"] == result["dwg_sha256"] == sha256((cn / "sheet.dwg").read_bytes()).hexdigest()
    for tag in ("cold", "warm"):
        out = tmp_path / tag
        report = plots.run_opensource_vector_delivery_verification(cn / "sheet.dxf", out)
        assert report["status"] == "passed", report["checks"]
        verified = report["checks"]["dwg_reopen_audit"]
        assert verified["conversion_reused"] is (tag == "warm")
        target = out / "sheet.dwg"
        assert verified["readback_dwg_sha256"] == sha256(target.read_bytes()).hexdigest()
        assert report["bound_files"]["delivered_dwg"]["sha256"] == verified["readback_dwg_sha256"]
        actual = cad_cn.load(target, out / "independent")
        assert actual.modelspace().query("DIMENSION").first.dxf.get("actual_measurement") == pytest.approx(120)
        assert not actual.layers.get("NoPlot").dxf.plot
        assert actual.header["$CECOLOR"] == 256
        for key in DIM_COLORS:
            assert follows_layer(actual.header["$" + key.upper()])
            assert follows_layer(actual.dimstyles.get("DIM").dxf.get(key))
        assert not inspect_sheet_integrity(actual)[0]


def test_new_sheet_rejects_lost_measurement_cache_before_publishing(tmp_path, bundled_tools, monkeypatch):
    src = tmp_path / "source.dxf"
    _sheet().saveas(src)
    load = cad_cn.load

    def stale(path, folder):
        doc = load(path, folder)
        if path.suffix.lower() == ".dwg":
            doc.modelspace().query("DIMENSION").first.dxf.actual_measurement = 0.0
        return doc

    monkeypatch.setattr(cad_cn, "load", stale)
    out = tmp_path / "new"
    result = _check(src, out, dwg=True)
    assert result["status"] == "blocked"
    assert any("原生标注缓存" in issue for issue in result["errors"])
    assert not (out / "sheet.dwg").exists() and not (out / "sheet.dxf").exists()


def test_studio_export_keeps_bylayer_after_recoloring_a_layer(tmp_path, bundled_tools):
    import base64
    from fastapi.testclient import TestClient
    from cad_skill_core.mcp.http_app import create_mcp_http_app

    doc = _sheet()
    cad_cn.normalize(doc, [], [])
    doc.layers.get("标注线").color = 5
    doc.modelspace().add_line((6, 10), (18, 10), dxfattribs={"layer": "标注线"})
    src = tmp_path / "part.dxf"
    doc.saveas(src)
    with TestClient(create_mcp_http_app(tmp_path / "web")) as client:
        upload = client.post("/api/v1/uploads", json={
            "filename": src.name, "content_base64": base64.b64encode(src.read_bytes()).decode("ascii"),
        })
        assert upload.status_code == 200, upload.text
        result = client.post("/api/v1/tasks/export-dwg", json={"dxf_path": upload.json()["uploaded_path"]})
        assert result.status_code == 200, result.text
        item = result.json()["artifacts"][0]
        dwg = Path(item["path"])
        assert sha256(dwg.read_bytes()).hexdigest() == item["sha256"]
        reopened = cad_cn.load(dwg, tmp_path / "readback-web")
    assert reopened.layers.get("标注线").color == 5
    assert follows_layer(reopened.header.get("$CECOLOR"))
    assert all(follows_layer(reopened.dimstyles.get("DIM").dxf.get(name)) for name in DIM_COLORS)
    assert any(e.dxf.layer == "标注线" and follows_layer(e.dxf.color) for e in reopened.modelspace().query("LINE"))


def test_drift_in_readback_cannot_publish_or_enter_the_cache(tmp_path, monkeypatch, bundled_tools):
    src = tmp_path / "source.dxf"
    _sheet().saveas(src)
    _check(src, tmp_path / "normalized")
    monkeypatch.setattr(ByLayerSelection, "preserve_candidate", lambda *a, **kw: None)
    output = tmp_path / "bad"
    result = plots.run_opensource_vector_delivery_verification(tmp_path / "normalized/sheet.dxf", output)
    assert result["status"] == "failed"
    assert not (output / "sheet.dwg").exists()
    assert not plots._LIBREDWG_ROUNDTRIP_CACHE
