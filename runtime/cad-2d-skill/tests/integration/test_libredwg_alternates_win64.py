"""Offline Win64 read/write fallback test with neither primary CLI present."""
import shutil

import ezdxf
import pytest

from cad_skill_core.cad_drivers import libredwg as libre
from cad_skill_core.cad_drivers import native_ops
from cad_skill_core.cad_drivers._libredwg_dimdec import resolve_dimdec
from cad_skill_core.cad_drivers._libredwg_plot import _BUNDLE
from cad_skill_core.cad_drivers.bylayer import ByLayerSelection
from cad_skill_core.cad_drivers.roundtrip import verify_dxf_structural_equivalence
from cad_skill_core.inspection.sheet_integrity import DIM_COLORS
from cad_skill_core.revision.common import sha256_file


@pytest.mark.parametrize("fmt", ["asc", "bin"])
def test_win64_alternates_keep_geometry_native_dimensions_colors_and_plot(tmp_path, monkeypatch, fmt):
    cli = native_ops._find_libredwg_cli("dxf2dwg")
    if cli is None or not all(libre.alt_tool(name, cli.parent) for name in ("dwg2dxf", "dxf2dwg")):
        pytest.skip("Requires the pinned LibreDWG 0.15 Win64 alternate CLIs")

    def no_native(*args, **kwargs):
        pytest.fail("No desktop CAD or external conversion during this check")

    monkeypatch.setattr(native_ops, "execute_native_cad_job", no_native)
    tools = tmp_path / "仅备用"
    tools.mkdir()
    for member in _BUNDLE:
        if member not in ("dwg2dxf.exe", "dxf2dwg.exe"):
            shutil.copyfile(cli.parent / member, tools / member)
    monkeypatch.setattr(libre, "_private_folder", lambda: tools)
    reader = libre.alt_tool("dwg2dxf", tools)
    writer = libre.alt_tool("dxf2dwg", tools)
    assert reader == tools / "dwgread.exe"
    assert writer == tools / "dwgwrite.exe"

    doc = ezdxf.new("R2018", units=4)
    doc.layers.add("辅助线", color=4, plot=False, lineweight=25)
    doc.layers.add("标注线", color=3, lineweight=18)
    doc.layers.add("粗实线", color=7, lineweight=50)
    doc.header["$CECOLOR"] = 256
    doc.dimstyles.add("机械标注", dxfattribs={**dict.fromkeys(DIM_COLORS, 256), "dimdec": 0, "dimzin": 8})
    model = doc.modelspace()
    model.add_line((0, 0), (80, 0), dxfattribs={"layer": "粗实线"})
    model.add_text("不应打印 ±0.1", height=3.5, dxfattribs={"layer": "辅助线", "insert": (10, 70)})
    model.add_linear_dim(
        base=(40, 10), p1=(0, 0), p2=(80, 0), dimstyle="机械标注", dxfattribs={"layer": "标注线"},
    ).render()
    src = tmp_path / "零件 薄板.dxf"
    doc.saveas(src, fmt=fmt)
    original = sha256_file(src)
    selection = ByLayerSelection.from_drawing(doc, include_default=True)
    assert selection.header and selection.styles["机械标注"]
    staged, dwg, raw = (tmp_path / name for name in ("input.dxf", "result.dwg", "readback.dxf"))
    libre.stage_dxf(src, staged)
    excluded = libre.nonplot_layers_for_writer(doc, writer)
    assert excluded == ("辅助线",)
    libre.encode_dwg(
        writer, staged, dwg, env=native_ops._minimal_cli_tool_env(tmp_path, writer), timeout=40,
        nonplot=excluded,
    )
    selection.preserve_candidate(dwg, writer, timeout=40)
    assert dwg.read_bytes().startswith(b"AC1032")
    assert libre.check_native_dimensions(src, dwg, reader, 40) == 1
    libre.read_dwg(reader, dwg, raw, env=native_ops._minimal_cli_tool_env(tmp_path, reader), timeout=40)
    decoded, evidence = resolve_dimdec(
        dwg, raw, reader, dwg_sha256=sha256_file(dwg), raw_sha256=sha256_file(raw), timeout=40,
    )
    assert evidence and any(
        x["style"] == "机械标注" and x["dwg_value"] == 0 for x in evidence["fields"]
    )
    reopened = ezdxf.readfile(decoded)
    selection.verify_readback(reopened)
    assert not reopened.audit().has_errors
    assert not reopened.layers.get("辅助线").dxf.plot
    assert reopened.dimstyles.get("机械标注").dxf.dimdec == 0
    assert reopened.modelspace().query("TEXT").first.dxf.text == "不应打印 ±0.1"
    assert reopened.modelspace().query("DIMENSION").first.get_measurement() == 80
    report = verify_dxf_structural_equivalence(src, decoded, compare_edit_geometry=True)
    assert report.status == "passed", report.issues
    assert sha256_file(src) == original
