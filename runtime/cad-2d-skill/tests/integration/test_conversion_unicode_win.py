"""Real, pinned Win64 converters with Unicode installation, source, TEMP and output paths."""
import json
from pathlib import Path
import shutil
import sys
import tempfile

import ezdxf
import pytest

from cad_skill_core import cli
from cad_skill_core.cad_drivers import libredwg, native_ops, offline_engines
from cad_skill_core.cad_drivers._libredwg_plot import _BUNDLE, verified_cli
from cad_skill_core.revision.common import sha256_file


pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows narrow-argv regression")


@pytest.fixture
def tools(tmp_path, monkeypatch):
    writer = native_ops._find_libredwg_cli("dxf2dwg")
    if writer is None or not all(verified_cli(writer.parent / name) for name in _BUNDLE if name.endswith(".exe")):
        pytest.skip("Requires the pinned LibreDWG Win64 tools")

    def forbidden(*args, **kwargs):
        pytest.fail("Offline conversion attempted to install a component or access desktop CAD")

    bundle = tmp_path / "安装 目录"
    folder = bundle / "dwg"
    folder.mkdir(parents=True)
    for name in _BUNDLE:
        shutil.copyfile(writer.parent / name, folder / name)
    scratch = tmp_path / "临时 文件"
    scratch.mkdir()
    for key in ("TEMP", "TMP", "TMPDIR"):
        monkeypatch.setenv(key, str(scratch))
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    monkeypatch.setattr(offline_engines, "bundle_root", lambda: bundle)
    monkeypatch.setattr(native_ops, "select_preferred_installation", forbidden)
    monkeypatch.setattr(native_ops, "execute_native_cad_job", forbidden)
    monkeypatch.setattr(native_ops, "setup_libredwg_converter", forbidden)
    # Removal of a private tool must never select the original distribution.
    monkeypatch.setenv("LIBREDWG_BIN_DIR", str(writer.parent))
    return folder


def _convert(source, output, capsys, *, expected=0):
    rc = cli.main(["convert", str(source), "--output-dir", str(output), "--json"])
    captured = capsys.readouterr()
    assert rc == expected, captured
    return json.loads(captured.out)


@pytest.mark.parametrize("missing", [(), ("dwg2dxf.exe",), ("dxf2dwg.exe", "dwg2dxf.exe")])
def test_chinese_cli_roundtrip_and_failed_readback_never_replaces_output(tools, tmp_path, capsys, missing):
    for name in missing:
        (tools / name).unlink()
    source = tmp_path / "输入 图纸" / "箱体 端盖.dxf"
    source.parent.mkdir()
    doc = ezdxf.new("R2018", units=4)
    doc.layers.add("粗实线", color=7, lineweight=50)
    model = doc.modelspace()
    model.add_line((0, 0), (80, 0), dxfattribs={"layer": "粗实线"})
    model.add_text("箱体 ±0.1", height=3.5, dxfattribs={"insert": (10, 25)})
    model.add_linear_dim(base=(40, 10), p1=(0, 0), p2=(80, 0)).render()
    doc.saveas(source)
    original = sha256_file(source)
    output = tmp_path / "转换 副本"
    report = _convert(source, output, capsys)
    dwg = output / "箱体 端盖.dwg"
    writer = "libredwg-alt" if "dxf2dwg.exe" in missing else "libredwg"
    reader = "libredwg-alt" if "dwg2dxf.exe" in missing else "libredwg"
    assert report["engine_id"] == writer and report["readback_engine_id"] == reader
    assert report["roundtrip_verified"] and report["fallback_used"] == bool(missing)
    assert report["checked_native_dimensions"] == 1 and report["delivery_allowed"] is False
    assert Path(report["output_path"]) == dwg and report["output_sha256"] == sha256_file(dwg)
    decoder = tools / ("dwgread.exe" if missing else "dwg2dxf.exe")
    assert libredwg.check_native_dimensions(source, dwg, decoder, 40) == 1

    imported = _convert(dwg, output, capsys)
    dxf = output / source.name
    assert imported["engine_id"] == reader and Path(imported["output_path"]) == dxf
    reopened = ezdxf.readfile(dxf)
    assert not reopened.audit().has_errors
    assert reopened.modelspace().query("LINE").first.dxf.layer == "粗实线"
    assert reopened.modelspace().query("TEXT").first.dxf.text == "箱体 ±0.1"
    assert reopened.modelspace().query("DIMENSION").first.get_measurement() == 80

    for name in ("dwg2dxf.exe", "dwgread.exe"):
        (tools / name).unlink(missing_ok=True)
    failure = _convert(source, output, capsys, expected=1)
    assert not failure["roundtrip_verified"] and "output_path" not in failure
    assert any(step["operation"] == "readback" for step in failure["engine_attempts"])
    assert set(output.iterdir()) == {dwg, dxf}
    assert sha256_file(dwg) == report["output_sha256"] and sha256_file(dxf) == imported["output_sha256"]
    assert sha256_file(source) == original


def test_pdf_fast_path_without_dimensions_can_read_across_chinese_directories(tmp_path, tools):
    source = tmp_path / "无标注 原图.dxf"
    doc = ezdxf.new("R2018", units=4)
    doc.modelspace().add_circle((25, 10), 5)
    doc.saveas(source)
    original = sha256_file(source)
    dwg, dxf = tmp_path / "编 码" / "output.dwg", tmp_path / "回 读" / "readback.dxf"
    dwg.parent.mkdir()
    dxf.parent.mkdir()
    writer, reader = tools / "dxf2dwg.exe", tools / "dwg2dxf.exe"
    libredwg.encode_dwg(writer, source, dwg, env=native_ops._minimal_cli_tool_env(dwg.parent, writer),
                        timeout=40, nonplot=())
    libredwg.read_dwg(reader, dwg, dxf, env=native_ops._minimal_cli_tool_env(dxf.parent, reader), timeout=40)
    assert ezdxf.readfile(dxf).modelspace().query("CIRCLE").first.dxf.radius == 5
    assert sha256_file(source) == original
    assert list(dwg.parent.iterdir()) == [dwg] and list(dxf.parent.iterdir()) == [dxf]
