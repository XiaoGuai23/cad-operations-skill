"""Exercise verified Win64 command fallback in the actual DWG + PDF delivery workflow."""
from pathlib import Path
import shutil
import time

import ezdxf
import pytest

from cad_skill_core import delivery_copy, drawing_time_io
from cad_skill_core.cad_drivers import libredwg, native_ops, offline_engines, vector_pdf_delivery
from cad_skill_core.cad_drivers._libredwg_plot import _BUNDLE, verified_cli
from cad_skill_core.cad_drivers.delivery_evidence import verify_delivery_evidence_freshness
from cad_skill_core.revision.common import sha256_file


@pytest.mark.parametrize("missing_pair", [True, False])
def test_bundled_fallback_rechecks_the_delivered_dwg(tmp_path, monkeypatch, missing_pair):
    pytest.importorskip("matplotlib")
    writer = native_ops._find_libredwg_cli("dxf2dwg")
    if writer is None or not all(verified_cli(writer.parent / name) for name in _BUNDLE if name.endswith(".exe")):
        pytest.skip("Requires the pinned LibreDWG Win64 tools")

    def forbidden(*args, **kwargs):
        pytest.fail("A file-only job attempted external CAD discovery or execution")

    bundle = tmp_path / "bundle"
    folder = bundle / "dwg"
    folder.mkdir(parents=True)
    for name in _BUNDLE:
        if not missing_pair or name not in ("dwg2dxf.exe", "dxf2dwg.exe"):
            shutil.copyfile(writer.parent / name, folder / name)
    monkeypatch.setattr(offline_engines, "bundle_root", lambda: bundle)
    monkeypatch.setattr(native_ops, "execute_native_cad_job", forbidden)
    monkeypatch.setattr(native_ops, "select_preferred_installation", forbidden)
    read_dwg = libredwg.read_dwg
    readers = []

    def simulate_reader_failure(reader, *args, **kwargs):
        readers.append(reader.name)
        if reader.name == "dwg2dxf.exe":
            raise OSError("primary reader failed")
        return read_dwg(reader, *args, **kwargs)

    monkeypatch.setattr(libredwg, "read_dwg", simulate_reader_failure)
    source = tmp_path / "零件.dxf"
    drawing = ezdxf.new("R2018", units=4)
    drawing.layers.add("粗实线", color=1)
    model = drawing.modelspace()
    model.add_line((0, 0), (50, 0), dxfattribs={"layer": "粗实线"})
    model.add_circle((25, 10), radius=5)
    model.add_linear_dim(base=(0, 20), p1=(0, 0), p2=(50, 0)).render()
    drawing.saveas(source)
    digest = sha256_file(source)
    report = vector_pdf_delivery.run_opensource_vector_delivery_verification(source, tmp_path / "out")
    assert report["status"] == "passed", report["checks"]["dwg_reopen_audit"]
    driver = report["driver"]
    assert driver["engine_id"] == ("libredwg-alt" if missing_pair else "libredwg")
    assert driver["readback_engine_id"] == "libredwg-alt"
    assert driver["fallback_used"] is True
    assert report["checks"]["dwg_reopen_audit"]["native_dimensions"]["count"] == 1
    assert report["checks"]["dwg_reopen_audit"]["conversion_reused"] is False
    assert verify_delivery_evidence_freshness(report, allowed_roots=[tmp_path])["fresh"]
    assert sha256_file(source) == digest
    assert not any(key[0] == digest for key in vector_pdf_delivery._LIBREDWG_ROUNDTRIP_CACHE)
    assert readers == (["dwgread.exe"] if missing_pair else ["dwg2dxf.exe", "dwgread.exe"])

    dwg = Path(report["bound_files"]["delivered_dwg"]["path"])
    assert drawing_time_io._read_dwg(dwg).duration_seconds >= 0
    assert "HEADER" in delivery_copy._read_dwg(dwg)
    # Windows may briefly retain the image mapping of a just-exited child.
    # Retry only this fixture write. Never retry a conversion or its assertions.
    reader = folder / "dwgread.exe"
    deadline = time.monotonic() + 3.0
    while True:
        try:
            reader.write_bytes(b"invalid reader")
            break
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
    assert reader.read_bytes() == b"invalid reader"
    with pytest.raises(ValueError):
        drawing_time_io._read_dwg(dwg)
    with pytest.raises(ValueError):
        delivery_copy._read_dwg(dwg)
    assert sha256_file(dwg) == report["bound_files"]["delivered_dwg"]["sha256"]
