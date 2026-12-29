"""Exercise the outer conversion routes, not just an individual command."""
from pathlib import Path
import shutil
import subprocess

import ezdxf
import pytest

from cad_skill_core.cad_drivers import native_ops as ops
from cad_skill_core.cad_drivers import offline_engines as route
from cad_skill_core.dxf_metadata import save_dxf


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    monkeypatch.setattr(route, "bundle_root", lambda: tmp_path)
    dxf, dwg = tmp_path / "source.dxf", tmp_path / "source.dwg"
    doc = ezdxf.new("R2010", setup=True)
    doc.modelspace().add_line((5, 3), (45, 3))
    save_dxf(doc, dxf)
    dwg.write_bytes(b"AC1027" + bytes(200))
    return dxf, dwg, tmp_path / "output"


def _unavailable(*args, **kwargs):
    return {"status": "unavailable", "error_code": "engine-unavailable"}


@pytest.mark.parametrize("code", [0xC0000005, -1073741819, -11, 9])
def test_private_reader_crash_or_failure_retained_without_command(bundle, monkeypatch, code):
    dxf, dwg, out = bundle

    def read(src, folder, *, _alternate, **kwargs):
        if _alternate:
            return _unavailable()
        (folder / "r.dxf").write_bytes(b"partial")
        raise subprocess.CalledProcessError(code, ["private-name.exe", "sensitive.dwg"])

    def sharp(src, folder, stem, *, reading, timeout):
        assert reading and src == dwg and timeout == 6.5
        reopened = folder / (stem + ".dxf")
        shutil.copyfile(dxf, reopened)
        return {"status": "succeeded", "dxf_path": str(reopened), "driver_id": route.SHARP}

    monkeypatch.setattr(ops, "_read_dwg_candidate", read)
    monkeypatch.setattr(route, "sharp_convert", sharp)
    result = ops.convert_dwg_to_dxf_verified(dwg, out, timeout_seconds=6.5)
    assert result["engine_id"] == route.SHARP and result["fallback_used"]
    assert Path(result["dxf_path"]).read_bytes() == dxf.read_bytes()
    attempts = result["engine_attempts"]
    assert [entry["engine_id"] for entry in attempts] == list(route.ENGINES)
    assert attempts[0]["exit_code"] == code
    assert attempts[0]["error_code"] == ("conversion-failed" if code == 9 else "engine-crashed")
    assert "sensitive.dwg" not in str(result) and "private-name" not in str(result)
    assert not list(out.rglob("r.dxf"))


def test_writer_timeout_and_bad_first_readback_recover_before_publish(bundle, monkeypatch):
    dxf, dwg, out = bundle

    def write(src, folder, *, _alternate, timeout_seconds, **kwargs):
        assert src == dxf and timeout_seconds == 7
        if not _alternate:
            raise subprocess.TimeoutExpired("sensitive", timeout_seconds)
        result = folder / "w.dwg"
        shutil.copyfile(dwg, result)
        return {"status": "succeeded", "dwg_path": str(result), "driver_id": "libredwg"}

    def read(src, folder, *, _alternate, **kwargs):
        assert not (out / "exported.dwg").exists()
        reopened = folder / "r.dxf"
        if _alternate:
            other = ezdxf.new("R2010", setup=True)
            other.modelspace().add_line((5, 3), (45, 90))
            save_dxf(other, reopened)
        else:
            shutil.copyfile(dxf, reopened)
        return {"status": "succeeded", "dxf_path": str(reopened), "driver_id": "libredwg"}

    monkeypatch.setattr(ops, "_write_dwg_candidate", write)
    monkeypatch.setattr(ops, "_read_dwg_candidate", read)
    monkeypatch.setattr(route, "sharp_convert", _unavailable)
    result = ops.convert_dxf_to_dwg_verified(dxf, out, timeout_seconds=7)
    assert result["status"] == "succeeded", result
    assert result["roundtrip_verified"] and result["fallback_used"]
    assert result["engine_id"] == route.ALTERNATE
    assert result["readback_engine_id"] == route.PRIMARY
    assert [a["error_code"] for a in result["engine_attempts"]] == [
        "timeout", None, None, "verification-failed", None, None,
    ]
    assert Path(result["dwg_path"]).read_bytes() == dwg.read_bytes()


@pytest.mark.parametrize("reading", [True, False])
def test_failure_never_replaces_existing_output_or_leaves_candidate(bundle, monkeypatch, reading):
    dxf, dwg, out = bundle
    out.mkdir()
    original = out / ("converted.dxf" if reading else "exported.dwg")
    original.write_bytes(b"existing")

    def crash(src, folder, **kwargs):
        (folder / "partial.dat").write_bytes(b"unfinished")
        raise subprocess.CalledProcessError(0xC0000005, ["convert", "private-input"])

    monkeypatch.setattr(ops, "_read_dwg_candidate", crash)
    monkeypatch.setattr(ops, "_write_dwg_candidate", crash)
    monkeypatch.setattr(route, "sharp_convert", _unavailable)
    result = (ops.convert_dwg_to_dxf_verified(dwg, out) if reading
              else ops.convert_dxf_to_dwg_verified(dxf, out))
    assert result["status"] == "failed" and result["error_code"] == "engine-crashed"
    assert len(result["engine_attempts"]) == 3
    assert "private-input" not in str(result)
    assert [p for p in out.rglob("*") if p.is_file()] == [original]
    assert original.read_bytes() == b"existing"


@pytest.mark.parametrize("reading", [True, False])
def test_changed_source_never_passed_to_later_engines(bundle, monkeypatch, reading):
    dxf, dwg, out = bundle
    calls = []

    def swap(src, folder, **kwargs):
        calls.append(src)
        src.write_bytes(b"replacement")
        raise subprocess.TimeoutExpired("convert", 3)

    monkeypatch.setattr(ops, "_read_dwg_candidate", swap)
    monkeypatch.setattr(ops, "_write_dwg_candidate", swap)
    monkeypatch.setattr(route, "sharp_convert", _unavailable)
    if reading:
        with pytest.raises(ValueError, match="DWG changed"):
            ops.convert_dwg_to_dxf_verified(dwg, out)
    else:
        result = ops.convert_dxf_to_dwg_verified(dxf, out)
        assert result["error_code"] == "verification-failed"
    assert calls == [dwg if reading else dxf]
    assert not any(p.is_file() for p in out.rglob("*"))


@pytest.mark.parametrize("timeout", [0, -1, True, float("inf"), float("nan")])
def test_timeout_rejected_before_engine_discovery(bundle, timeout):
    dxf, dwg, out = bundle
    for convert, path in [(ops.convert_dxf_to_dwg_verified, dxf), (ops.convert_dwg_to_dxf_verified, dwg)]:
        with pytest.raises(ValueError):
            convert(path, out, timeout_seconds=timeout)
    assert not out.exists()


def test_legacy_file_job_stays_offline_without_primary_tools(bundle, monkeypatch):
    dxf, dwg, out = bundle

    def forbidden(*args, **kwargs):
        pytest.fail("The conversion helper must not launch desktop CAD or look up PATH tools in a bundle")

    def sharp(src, folder, stem, *, reading, timeout):
        ext = "dxf" if reading else "dwg"
        result = folder / (stem + "." + ext)
        shutil.copyfile(dxf if reading else dwg, result)
        return {"status": "succeeded", ext + "_path": str(result), "driver_id": route.SHARP}

    monkeypatch.setattr(ops, "execute_native_cad_job", forbidden)
    monkeypatch.setattr(ops.shutil, "which", forbidden)
    monkeypatch.setattr(route, "sharp_convert", sharp)
    imported = ops.convert_dwg_to_dxf_verified(dwg, out, libredwg_only=False)
    assert imported["engine_id"] == route.SHARP
    exported = ops.convert_dxf_to_dwg_verified(dxf, out, libredwg_only=False)
    assert exported["engine_id"] == exported["readback_engine_id"] == route.SHARP
    assert exported["roundtrip_verified"] and exported["fallback_used"]


@pytest.mark.parametrize("defect", ["truncated", "missing", "outside", "invalid"])
def test_unusable_output_advances_to_next_isolated_attempt(bundle, monkeypatch, defect):
    dxf, dwg, out = bundle
    originals = dxf.read_bytes(), dwg.read_bytes()
    out.mkdir()
    previous = out / "exported.dwg"
    previous.write_bytes(b"previous result")

    def candidate(source, folder, *, _alternate, **kwargs):
        reading = source.suffix == ".dwg"
        ext = "dxf" if reading else "dwg"
        original = dxf if reading else dwg
        result = folder / ("r.dxf" if reading else "w.dwg")
        if _alternate:
            shutil.copyfile(original, result)
        elif defect == "truncated":
            result.write_bytes(original.read_bytes()[:20])
        elif defect == "outside":
            result = original
        elif defect == "invalid":
            result.write_bytes(b"not a drawing" * 10)
        return {"status": "succeeded", ext + "_path": str(result), "driver_id": route.PRIMARY}

    monkeypatch.setattr(ops, "_read_dwg_candidate", candidate)
    monkeypatch.setattr(ops, "_write_dwg_candidate", candidate)
    monkeypatch.setattr(route, "sharp_convert", _unavailable)
    for convert, src in ((ops.convert_dwg_to_dxf_verified, dwg), (ops.convert_dxf_to_dwg_verified, dxf)):
        result = convert(src, out)
        assert result["status"] == "succeeded" and result["engine_id"] == route.ALTERNATE, result
        assert result["engine_attempts"][0]["status"] == "failed"
        assert result["fallback_used"]
    assert previous.read_bytes() == b"previous result"
    assert (dxf.read_bytes(), dwg.read_bytes()) == originals


@pytest.mark.parametrize("empty", [False, True])
def test_a_partial_read_must_not_be_recovered_as_a_valid_empty_drawing(bundle, monkeypatch, empty):
    from cad_skill_core.cad_drivers import libredwg

    dxf, dwg, out = bundle
    data = dxf.read_bytes()
    partial = b"0\nEOF\n" if empty else data[:data.index(b"ENTITIES") + 8]

    def output(reader, src, dst, **kwargs):
        dst.write_bytes(partial if reader.stem == "dwg2dxf" else data)

    monkeypatch.setattr(libredwg, "read_dwg", output)
    monkeypatch.setattr(route, "packaged_tool", lambda tool: dwg.parent / (tool + ".exe"))
    monkeypatch.setattr(route, "sharp_convert", _unavailable)
    imported = ops.convert_dwg_to_dxf_verified(dwg, out)
    assert imported["engine_id"] == route.ALTERNATE
    assert imported["engine_attempts"][0]["status"] == "failed"
    assert Path(imported["dxf_path"]).read_bytes() == data
    pinned = ops.convert_dwg_to_dxf_verified(dwg, out, _required_reader=route.PRIMARY)
    assert pinned["status"] == "failed" and len(pinned["engine_attempts"]) == 1


@pytest.mark.parametrize("version", ["R12", "R2018"])
def test_complete_binary_dxf_is_not_mistaken_for_truncated_text(bundle, monkeypatch, version):
    _, dwg, out = bundle
    drawing = ezdxf.new(version)
    drawing.modelspace().add_line((0, 0), (1, 2))

    def binary(src, folder, **kwargs):
        path = folder / "r.dxf"
        drawing.saveas(path, fmt="bin")
        return {"status": "succeeded", "dxf_path": str(path), "driver_id": route.PRIMARY}

    monkeypatch.setattr(ops, "_read_dwg_candidate", binary)
    imported = ops.convert_dwg_to_dxf_verified(dwg, out)
    assert imported["status"] == "succeeded" and imported["engine_id"] == route.PRIMARY
    assert len(ezdxf.readfile(imported["dxf_path"]).modelspace()) == 1
