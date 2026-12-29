"""A packaged engine status query is a snapshot, never permission to start a program."""
from collections import Counter
import hashlib
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from cad_skill_core.cad_drivers import _libredwg_plot as pins
from cad_skill_core.cad_drivers import libredwg, native_ops, offline_engines


@pytest.fixture
def private_tools(tmp_path, monkeypatch):
    folder = tmp_path / "私有 目录" / "dwg"
    folder.mkdir(parents=True)
    members = {name: hashlib.sha256(name.encode()).hexdigest() for name in pins._BUNDLE}
    for name in members:
        (folder / name).write_bytes(name.encode())
    monkeypatch.setattr(pins, "_BUNDLE", members)
    monkeypatch.setattr(pins, "sys", SimpleNamespace(platform="win32", maxsize=2**63 - 1))
    monkeypatch.setattr(offline_engines, "bundle_root", lambda: folder.parent)
    monkeypatch.setattr(offline_engines, "sharp_worker", lambda: folder.parent / "acadsharp")
    return folder


def _probe():
    return native_ops.probe_dwg_converter_status(libredwg_only=True)


def test_one_dependency_read_per_probe_and_no_saved_status(private_tools, monkeypatch):
    reads = Counter()

    def trace_digest(stream, algorithm):
        reads[Path(stream.name).name] += 1
        return hashlib.file_digest(stream, algorithm)

    monkeypatch.setattr(pins, "hashlib", SimpleNamespace(file_digest=trace_digest))
    ready = _probe()
    assert ready["ready"] and "降级" not in ready["hint_zh"]
    assert reads == Counter(pins._BUNDLE.keys())
    assert _probe() == ready
    assert reads == Counter({name: 2 for name in pins._BUNDLE})

    dep = private_tools / "libredwg-0.dll"
    dep.write_bytes(b"changed")
    assert _probe()["available_engines"] == ["acadsharp"]
    dep.write_bytes(dep.name.encode())
    assert _probe() == ready
    (private_tools / "extra.DLL").write_bytes(b"unexpected")
    assert _probe()["available_engines"] == ["acadsharp"]


@pytest.mark.parametrize(("program", "engine", "direction"), [
    ("dwg2dxf", "libredwg", "read"), ("dxf2dwg", "libredwg", "write"),
    ("dwgread", "libredwg-alt", "read"), ("dwgwrite", "libredwg-alt", "write"),
])
def test_one_missing_direction_is_visible_even_with_all_engines(private_tools, program, engine, direction):
    tool = private_tools / f"{program}.exe"
    tool.unlink()
    status = _probe()
    assert status["available_engines"] == ["libredwg", "libredwg-alt", "acadsharp"]
    assert status["ready"] and not status["offline_engines"][engine][direction]
    assert "降级" in status["hint_zh"] and program in status["hint_zh"]
    tool.write_bytes(tool.name.encode())
    assert _probe()["offline_engines"][engine][direction]


@pytest.mark.parametrize(("missing", "can_import", "hint"), [
    (("dwg2dxf", "dwgread"), False, "无法导入或回读"),
    (("dxf2dwg", "dwgwrite"), True, "仅可导入"),
])
def test_no_verified_export_when_only_one_direction_remains(private_tools, monkeypatch, missing, can_import, hint):
    monkeypatch.setattr(offline_engines, "sharp_worker", lambda: None)
    for name in missing:
        (private_tools / f"{name}.exe").unlink()
    status = _probe()
    assert status["import_ready"] is can_import
    assert not status["ready"] and not status["export_ready"] and not status["can_auto_install"]
    assert hint in status["hint_zh"]


def test_probe_does_not_authorize_execution_after_dll_change(private_tools, monkeypatch):
    status = _probe()
    assert status["ready"]
    reader = Path(status["dwg2dxf_path"])
    (private_tools / "libiconv-2.dll").write_bytes(b"changed after probe")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unverified program started"))
    with pytest.raises(ValueError, match="校验失败"):
        libredwg.read_dwg(reader, private_tools / "a.dwg", private_tools / "b.dxf", env={}, timeout=2)


def test_bundle_location_stays_bound_to_the_loaded_module(tmp_path, monkeypatch):
    root = offline_engines.bundle_root()
    location = tmp_path / ("src" if root else "py/pkgs") / "cad_skill_core/cad_drivers/offline_engines.py"
    monkeypatch.setattr(offline_engines, "__file__", str(location))
    assert offline_engines.bundle_root() == root


@pytest.mark.parametrize("damaged", [False, True])
def test_bundle_is_the_default_even_for_legacy_probe_or_force_setup(private_tools, monkeypatch, damaged):
    def forbidden(*args, **kwargs):
        pytest.fail("A bundled installation must not use PATH, download tools or probe a desktop CAD")

    import urllib.request

    monkeypatch.setattr(native_ops, "select_preferred_installation", forbidden)
    monkeypatch.setattr(native_ops.shutil, "which", forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    if damaged:
        (private_tools / "libredwg-0.dll").write_bytes(b"damaged")
        monkeypatch.setattr(offline_engines, "sharp_worker", lambda: None)
    for status in (
        native_ops.probe_dwg_converter_status(),
        native_ops.probe_dwg_converter_status(prefer_libredwg=True),
        _probe(),
        native_ops.setup_libredwg_converter(force=True),
    ):
        assert status["bundled"] and not status["can_auto_install"]
        assert status["ready"] is not damaged
        assert "下载" not in status["hint_zh"]
        assert ("修复" if damaged else "自动") in status["hint_zh"]


def test_broken_install_marker_blocks_path_and_network_even_without_a_valid_root(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Broken package must not be replaced by a different executable")

    import urllib.request

    monkeypatch.setattr(offline_engines, "bundle_root", lambda: None)
    monkeypatch.setattr(offline_engines, "bundle_needs_repair", lambda: True)
    monkeypatch.setattr(native_ops, "select_preferred_installation", forbidden)
    monkeypatch.setattr(native_ops.shutil, "which", forbidden)
    monkeypatch.setattr(native_ops.os, "get_exec_path", forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    assert native_ops._find_libredwg_cli("dwg2dxf") is None
    for status in (native_ops.probe_dwg_converter_status(), native_ops.setup_libredwg_converter(force=True)):
        assert status["bundled"] and not status["can_auto_install"]
        assert not status["ready"] and not status["import_ready"] and not status["export_ready"]
        assert status["available_engines"] == [] and "修复" in status["hint_zh"]
