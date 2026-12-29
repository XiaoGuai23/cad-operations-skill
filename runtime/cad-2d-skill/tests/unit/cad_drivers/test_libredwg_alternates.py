"""Backup LibreDWG CLIs must stay inside their verified distribution."""
import hashlib
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from cad_skill_core.cad_drivers import _libredwg_plot as pins
from cad_skill_core.cad_drivers import libredwg as libre


@pytest.fixture
def distribution(tmp_path, monkeypatch):
    # Synthetic per-file digests let these selection tests run on Linux, too.
    folder = tmp_path / "隔离 运行"
    folder.mkdir()
    members = {name: hashlib.sha256(name.encode()).hexdigest() for name in pins._BUNDLE}
    for name in members:
        (folder / name).write_bytes(name.encode())
    monkeypatch.setattr(pins, "_BUNDLE", members)
    monkeypatch.setattr(pins, "sys", SimpleNamespace(platform="win32", maxsize=2**63 - 1))
    monkeypatch.setattr(libre, "_private_folder", lambda: folder)
    return folder


def test_independent_executables_still_require_their_own_dlls(distribution, monkeypatch):
    home = distribution
    monkeypatch.setenv("PATH", str(home))
    writer, reader = home / "dwgwrite.exe", home / "dwgread.exe"
    (home / "dxf2dwg.exe").unlink()
    (home / "dwg2dxf.exe").write_bytes(b"changed")
    assert libre.alt_tool("dxf2dwg", home) == writer
    assert libre.alt_tool("dwg2dxf", home) == reader
    assert pins.supported(writer)
    assert libre.alt_tool("dwg2dxf", home.parent) is None
    assert libre.alt_tool("dwg2dxf", Path(".")) is None
    assert libre.alt_tool("../dwg2dxf", home) is None
    assert not pins.verified_cli(home / "dwg2dxf.exe")
    assert not pins.verified_cli(home / "libiconv-2.dll")
    assert not pins.verified_cli(home / "unlisted.exe")
    reader.write_bytes(b"changed")
    assert libre.alt_tool("dwg2dxf", home) is None
    assert libre.alt_tool("dxf2dwg", home) == writer
    assert not pins.supported(writer)  # plot and color corrections also require verified JSON
    (home / "libredwg-0.dll").write_bytes(b"changed")
    assert libre.alt_tool("dxf2dwg", home) is None


def test_verified_bundle_rejects_foreign_libraries_and_executables(distribution, monkeypatch):
    from cad_skill_core.cad_drivers import offline_engines

    home = distribution.parent / "dwg"
    home.mkdir()
    for item in distribution.iterdir():
        (home / item.name).write_bytes(item.read_bytes())
    monkeypatch.setattr(offline_engines, "bundle_root", lambda: home.parent)
    assert pins.verified_cli(home / "dwgread.exe")
    assert not pins.verified_cli(distribution / "dwgread.exe")
    (home / "unexpected.DLL").write_bytes(b"untrusted")
    assert not pins.verified_cli(home / "dwgread.exe")
    assert not pins.supported(home / "dxf2dwg.exe")


@pytest.mark.parametrize("program", ["dwgread.exe", "dwgwrite.exe", "dwg2dxf.exe", "dxf2dwg.exe"])
def test_changed_program_cannot_run_after_selection(distribution, monkeypatch, program):
    home = distribution
    exe = home / program
    assert pins.verified_cli(exe)
    exe.write_bytes(b"replaced after discovery")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("Changed program started"))
    with pytest.raises(ValueError, match="校验失败"):
        if program in {"dwgread.exe", "dwg2dxf.exe"}:
            libre.read_dwg(exe, home / "input.dwg", home / "output.dxf", env={}, timeout=2)
        else:
            libre._encode_private(
                exe, home / "input.dxf", home / "output.dwg", env={}, timeout=2, nonplot=(),
            )


def test_read_dwg_rechecks_dependencies_and_preserves_arguments(distribution, monkeypatch):
    folder = distribution
    src, dst = folder / "齿轮 输入.dwg", folder / "齿轮 输出.dxf"
    reader = folder / "dwgread.exe"
    assert libre.reader_command(folder / "dwg2dxf.exe", src, dst) == [
        str(folder / "dwg2dxf.exe"), "-y", "-o", str(dst), str(src),
    ]

    def replaced_during_read(argv, **kw):
        assert argv == [str(reader), "-O", "DXF", "-o", str(dst), str(src)]
        assert kw["check"] and kw["timeout"] == 3 and kw["env"] == {"LANG": "C"}
        (folder / "libiconv-2.dll").write_bytes(b"changed during read")

    monkeypatch.setattr(subprocess, "run", replaced_during_read)
    with pytest.raises(ValueError, match="校验失败"):
        libre.read_dwg(reader, src, dst, env={"LANG": "C"}, timeout=3)


def test_reject_external_lookalike_in_private_runtime(distribution, monkeypatch):
    home = distribution
    external = home.parent / "other"
    external.mkdir()
    for p in home.iterdir():
        (external / p.name).write_bytes(p.read_bytes())
    assert pins.verified_cli(external / "dwgread.exe")
    assert libre.alt_tool("dwg2dxf", external) is None
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("Foreign program started"))
    with pytest.raises(ValueError, match="路径不匹配"):
        libre.read_dwg(external / "dwg2dxf.exe", home / "input.dwg", home / "r.dxf", env={}, timeout=3)


def test_text_mode_is_decoded_exactly_once_only_for_complete_backup_exports(tmp_path):
    standard = tmp_path / "dwg2dxf.exe"
    alternate = tmp_path / "dwgread.exe"
    dst = tmp_path / "rb.dxf"
    reference = "999\r\nLibreDWG 0.15\r\n  1\r\n  粗实线 ±0.01  \r\n  0\r\nEOF\r\n".encode()
    wire = reference.replace(b"\n", b"\r\n")
    dst.write_bytes(wire)
    libre.finish_reader(standard, dst)
    assert dst.read_bytes() == wire
    libre.finish_reader(alternate, dst)
    assert dst.read_bytes() == reference
    for broken in (wire[:-1], wire.replace(b"EOF\r\r\n", b"EOF\r\n"), wire.replace(b"0.15", b"0.00")):
        dst.write_bytes(broken)
        with pytest.raises(ValueError, match="DXF"):
            libre.finish_reader(alternate, dst)
        assert dst.read_bytes() == broken


def test_external_primary_keeps_original_cli_contract(tmp_path, monkeypatch):
    monkeypatch.setattr(libre, "_private_folder", lambda: None)
    reader = tmp_path / "dwg2dxf"
    src, dst = tmp_path / "input.dwg", tmp_path / "converted.dxf"
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: calls.append(argv))
    libre.read_dwg(reader, src, dst, env={}, timeout=1)
    assert calls == [[str(reader), "-y", "-o", str(dst), str(src)]]
