"""Exercise actual DWG files with the bundled converter. Desktop CAD is never started."""
from hashlib import sha256
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import ezdxf
import pytest

from cad_skill_core.cad_drivers import native_ops, vector_pdf_delivery as plots


@pytest.fixture
def libredwg_tools(monkeypatch):
    from ezdxf.addons import odafc

    if sys.platform != "win32" or sys.maxsize < 2**32:
        pytest.skip("LibreDWG 0.15 Win64 regression")
    writer = native_ops._find_libredwg_cli("dxf2dwg")
    reader = native_ops._find_libredwg_cli("dwg2dxf")
    from cad_skill_core.cad_drivers._libredwg_plot import _BUNDLE, supported

    if not writer or not reader or reader.parent != writer.parent:
        pytest.skip("LibreDWG 0.15 Win64 converter unavailable")
    for name, digest in _BUNDLE.items():
        member = writer.parent / name
        if not member.is_file() or sha256(member.read_bytes()).hexdigest() != digest:
            pytest.skip("This LibreDWG installation does not match the pinned release")
    assert supported(writer)
    monkeypatch.setattr(native_ops, "execute_native_cad_job",
                        lambda *a, **kw: SimpleNamespace(status="unavailable", driver_id=None))
    monkeypatch.setattr(odafc, "is_installed", lambda: False)
    monkeypatch.setattr(plots, "_LIBREDWG_ROUNDTRIP_CACHE", {})
    return reader


def _sample(tmp_path):
    doc = ezdxf.new("R2018")
    doc.units = 4
    doc.layers.add("辅助线", color=4, plot=False, lineweight=25)
    doc.layers.get("辅助线").lock()
    doc.layers.add("VP-NoPlot", color=5, plot=False, lineweight=18)
    doc.layers.add("成图", color=7, plot=True, lineweight=25)
    m = doc.modelspace()
    m.add_line((0, 0), (100, 70), dxfattribs={"layer": "成图"})
    m.add_text("板厚 ±0.1", height=3.5, dxfattribs={"insert": (8, 50), "layer": "成图"})
    m.add_text("不应打印", height=3.5, dxfattribs={"insert": (10, 60), "layer": "辅助线"})
    m.add_circle((50, 45), 12, dxfattribs={"layer": "VP-NoPlot"})
    path = tmp_path / "layer-test.dxf"
    doc.saveas(path)
    return path


def _recheck(reader, drawing, folder):
    assert drawing.read_bytes()[:6] == b"AC1032"
    dest = folder / "independent.dxf"
    assert not dest.exists()
    subprocess.run([str(reader), "-o", str(dest), str(drawing)], check=True, timeout=45, cwd=folder,
                   env=native_ops._minimal_cli_tool_env(folder, reader), capture_output=True)
    doc = ezdxf.readfile(dest)
    assert not doc.audit().has_errors
    assert not doc.layers.get("辅助线").dxf.plot
    assert doc.layers.get("辅助线").is_locked()
    assert doc.layers.get("辅助线").dxf.lineweight == 25
    assert not doc.layers.get("VP-NoPlot").dxf.plot
    assert doc.layers.get("成图").dxf.plot
    assert {e.dxf.text for e in doc.modelspace().query("TEXT")} == {"板厚 ±0.1", "不应打印"}
    assert len(doc.modelspace().query("CIRCLE")) == 1


def test_verified_dwg_keeps_nonplot_layers(tmp_path, libredwg_tools):
    src = _sample(tmp_path)
    original = src.read_bytes()
    dst = tmp_path / "dwg"
    result = native_ops.convert_dxf_to_dwg_verified(src, dst)
    assert result["status"] == "succeeded", result
    assert result["driver_id"] == "libredwg" and result["roundtrip_verified"]
    _recheck(libredwg_tools, Path(result["dwg_path"]), dst)
    assert src.read_bytes() == original


def test_delivery_keeps_nonplot_geometry_but_omits_it_from_print(tmp_path, libredwg_tools):
    from pypdf import PdfReader

    src = _sample(tmp_path)
    initial = src.read_bytes()
    for tag in ("cold", "repeat"):
        out = tmp_path / tag
        result = plots.run_opensource_vector_delivery_verification(src, out)
        assert result["status"] == "passed", result["checks"]
        checks = result["checks"]
        assert checks["dwg_reopen_audit"]["conversion_reused"] is (tag == "repeat")
        assert checks["dxf_readback_equivalence"]["layer_state_check"]["changes"] == []
        assert checks["pdf_independent_replot_compare"]["status"] == "passed"
        _recheck(libredwg_tools, out / "layer-test.dwg", out)
        text = PdfReader(out / "layer-test.pdf").pages[0].extract_text()
        assert "板厚" in text and "不应打印" not in text
        assert initial == src.read_bytes()


def test_nonplot_layer_drift_after_writer_is_rejected(tmp_path, monkeypatch, libredwg_tools):
    src = _sample(tmp_path)
    real = subprocess.run

    def drift(args, *a, **kw):
        result = real(args, *a, **kw)
        if str(args[0]) == str(libredwg_tools):
            readback = Path(args[args.index("-o") + 1])
            d = ezdxf.readfile(readback)
            d.layers.get("辅助线").dxf.plot = 1
            d.saveas(readback)
        return result

    monkeypatch.setattr(subprocess, "run", drift)
    result = plots.run_opensource_vector_delivery_verification(src, tmp_path / "rejected")
    assert result["status"] == "failed"
    check = result["checks"]["dxf_readback_equivalence"]
    assert "ROUNDTRIP_LAYER_STATE_CHANGED" in check["summary"]
    assert not (tmp_path / "rejected" / "layer-test.dwg").exists()
    assert not plots._LIBREDWG_ROUNDTRIP_CACHE


def test_nonplot_worker_error_prevents_publication(tmp_path, monkeypatch, libredwg_tools):
    src = _sample(tmp_path)
    real = subprocess.run

    def reject_worker(args, *a, **kw):
        if "-I" in args and any(str(x).endswith("_libredwg_plot.py") for x in args):
            return subprocess.CompletedProcess(args, 1)
        return real(args, *a, **kw)

    monkeypatch.setattr(subprocess, "run", reject_worker)
    result = plots.run_opensource_vector_delivery_verification(src, tmp_path / "worker-failed")
    assert result["status"] == "failed"
    assert not (tmp_path / "worker-failed" / "layer-test.dwg").exists()
    assert not plots._LIBREDWG_ROUNDTRIP_CACHE
