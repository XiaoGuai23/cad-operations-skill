"""Exercise no-overwrite publication with a real filesystem and a PDF-only driver."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Barrier

import ezdxf
import pytest

from cad_skill_core.cad_drivers import delivery_evidence, native_ops, vector_pdf_delivery


def _source(tmp_path):
    doc = ezdxf.new("R2018")
    doc.modelspace().add_circle((1, 1), 1)
    source = tmp_path / "plate.dxf"
    doc.saveas(source)
    return source


def test_publish_rejects_damage_to_the_private_copy_before_rename(tmp_path, monkeypatch):
    source = tmp_path / "candidate.dwg"
    source.write_bytes(b"tested bytes")
    existing = tmp_path / "drawing.dwg"
    existing.write_bytes(b"user revision")
    copy = native_ops.shutil.copyfile

    def partial_copy(src, dst):
        copy(src, dst)
        Path(dst).write_bytes(b"incomplete")

    monkeypatch.setattr(native_ops.shutil, "copyfile", partial_copy)
    with pytest.raises(ValueError, match="changed"):
        native_ops._publish_output_safe(source, existing)
    assert existing.read_bytes() == b"user revision"
    assert not list(tmp_path.glob("drawing-v*")) and not list(tmp_path.glob(".drv-*.tmp"))


@pytest.mark.parametrize("changed", ["source", "dwg"])
def test_verified_dwg_rejects_input_or_candidate_swapped_during_readback(tmp_path, monkeypatch, changed):
    # Synthetic writer and reader isolate a race after an otherwise successful comparison.
    src = _source(tmp_path)
    out = tmp_path / "out"

    def candidate(source, stage, **kwargs):
        path = stage / "staged.dwg"
        path.write_bytes(b"AC1032" + bytes(128))
        return {"status": "succeeded", "dwg_path": str(path)}

    def reopen(path, stage, **kwargs):
        stage.mkdir()
        rb = stage / "readback.dxf"
        rb.write_bytes(src.read_bytes())
        replaced = src if changed == "source" else path
        # The geometry of the source is unchanged, but its bytes no longer match.
        if changed == "source":
            replaced.write_bytes(b"999\nlate edit\n" + replaced.read_bytes())
        else:
            replaced.write_bytes(b"AC1032" + b"z" * 128)
        return {"status": "succeeded", "dxf_path": str(rb)}

    monkeypatch.setattr(native_ops, "_write_dwg_candidate", candidate)
    monkeypatch.setattr(native_ops, "convert_dwg_to_dxf_verified", reopen)
    result = native_ops.convert_dxf_to_dwg_verified(src, out)
    assert result["status"] == "failed" and result["error_code"] == "verification-failed"
    assert not list(out.glob("*.dwg"))


def test_competing_publications_get_distinct_files(tmp_path, monkeypatch):
    existing = tmp_path / "part.dwg"
    existing.write_bytes(b"keep")
    sources = [tmp_path / f"{i}.dwg" for i in range(6)]
    for i, src in enumerate(sources):
        src.write_bytes(bytes([i]) * 128)
    copied = Barrier(len(sources))
    copy = native_ops.shutil.copyfile

    def synchronized_copy(src, dst):
        result = copy(src, dst)
        copied.wait(timeout=10)
        return result

    monkeypatch.setattr(native_ops.shutil, "copyfile", synchronized_copy)
    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        outputs = list(pool.map(lambda src: native_ops._publish_output_safe(src, existing), sources))

    assert len(set(outputs)) == len(sources)
    assert existing.read_bytes() == b"keep"
    for src, out in zip(sources, outputs):
        assert src.read_bytes() == out.read_bytes()
    assert not list(tmp_path.glob(".drv-*.tmp"))


def test_pdf_delivery_preserves_previous_plot_and_work_files(tmp_path, monkeypatch):
    src = _source(tmp_path)
    out = tmp_path / "plots"
    work = out / ".opensource-delivery-work"
    work.mkdir(parents=True)
    previous = out / "plate.pdf"
    old_replot = work / "plate.replot.pdf"
    previous.write_bytes(b"other drawing")
    old_replot.write_bytes(b"prior replot")
    monkeypatch.setattr(native_ops, "probe_dwg_converter_status", lambda **kw: {"export_ready": False})

    result = vector_pdf_delivery.run_opensource_vector_delivery_verification(src, out)

    assert previous.read_bytes() == b"other drawing"
    assert old_replot.read_bytes() == b"prior replot"
    binding = result["bound_files"]["delivered_pdf"]
    delivered = Path(binding["path"])
    assert delivered == out / "plate-v01.pdf"
    assert delivered.read_bytes().startswith(b"%PDF")
    assert sha256(delivered.read_bytes()).hexdigest() == binding["sha256"]


@pytest.mark.parametrize("fn", [
    vector_pdf_delivery.run_opensource_vector_delivery_verification,
    delivery_evidence.run_formal_delivery_verification,
    native_ops.convert_dxf_to_dwg_verified,
    native_ops._write_dwg_candidate,
    native_ops.convert_dwg_to_dxf_verified,
])
def test_conversions_require_single_output_stem(tmp_path, monkeypatch, fn):
    src = _source(tmp_path)
    monkeypatch.setattr(native_ops, "probe_dwg_converter_status", lambda **kw: {"export_ready": False})
    if fn is delivery_evidence.run_formal_delivery_verification:
        monkeypatch.setattr(delivery_evidence, "select_preferred_installation", lambda **kw: (None, "no CAD", "missing"))
    with pytest.raises(ValueError, match="output_stem"):
        fn(src, output_dir=tmp_path / "out", output_stem="../renamed")
    assert not list(tmp_path.glob("renamed.*"))


def test_explicit_opensource_pair_skips_unrelated_cad_probes(tmp_path, monkeypatch):
    tools = {"dwg2dxf": tmp_path / "reader", "dxf2dwg": tmp_path / "writer"}
    probes = []
    monkeypatch.setattr(native_ops, "_find_libredwg_cli", tools.get)
    monkeypatch.setattr(native_ops, "select_preferred_installation",
                        lambda **kw: (probes.append(kw), "no native driver", "missing"))
    assert native_ops.probe_dwg_converter_status(prefer_libredwg=True)["active_driver"] == "libredwg"
    assert not probes
    native_ops.probe_dwg_converter_status()
    assert len(probes) == 1
    del tools["dwg2dxf"]
    partial = native_ops.probe_dwg_converter_status(prefer_libredwg=True)
    if partial["active_driver"] != "odafc":
        assert partial["native_skip_reason"] == "no native driver"
    assert len(probes) == 2
