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


def test_active_large_dependency_is_rehashed_across_equal_size_changes(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import os

    dll = tmp_path / "library.dll"
    dll.write_bytes(b"a" * (9 << 20))
    before = dll.stat()
    expected = hashlib.sha256(dll.read_bytes()).hexdigest()
    marker = (before.st_atime_ns, before.st_mtime_ns)
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(pins._verified_member, dll, expected).result()
        with dll.open("r+b") as stream:
            stream.seek(-1, 2)
            stream.write(b"b")
        os.utime(dll, ns=marker)
        assert not pool.submit(pins._verified_member, dll, expected).result()


def test_delivery_routes_use_single_private_inventory_without_trusting_foreign_paths(private_tools, monkeypatch):
    from cad_skill_core.cad_drivers.vector_pdf_delivery import _delivery_cli_pair

    report = _probe()
    expected = private_tools / "dxf2dwg.exe", private_tools / "dwg2dxf.exe"
    seen = []

    def find(name):
        seen.append(name)
        return private_tools / (name + ".exe")

    monkeypatch.setattr(native_ops, "_find_libredwg_cli", find)
    assert _delivery_cli_pair(report) == expected
    assert not seen
    report["dxf2dwg_path"] = str(private_tools.parent / "dxf2dwg.exe")
    assert _delivery_cli_pair(report) == expected
    assert seen == ["dxf2dwg", "dwg2dxf"]
    report["bundled"] = False
    assert _delivery_cli_pair(report) == expected
    assert len(seen) == 4


def _probe():
    return native_ops.probe_dwg_converter_status(libredwg_only=True)


@pytest.mark.parametrize("name", ["dwg2dxf.exe", "dxf2dwg.exe"])
def test_packaged_conversion_rejects_an_identical_executable_outside_bundle(
        private_tools, tmp_path, monkeypatch, name):
    # The standalone doubles have a separate fixture. Actual package entry
    # points must still reject even matching binary bytes in another folder.
    import shutil

    other = tmp_path / "outside"
    shutil.copytree(private_tools, other)
    tool = other / name
    assert pins.verified_cli(private_tools / name)
    assert not pins.verified_cli(tool)

    def forbidden(*args, **kwargs):
        pytest.fail("An executable outside the bundle was launched")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    with pytest.raises(ValueError, match="路径不匹配"):
        if name == "dwg2dxf.exe":
            libredwg.read_dwg(tool, tmp_path / "model.dwg", tmp_path / "model.dxf",
                              env={}, timeout=2, ready=forbidden)
        else:
            libredwg._encode_private(tool, tmp_path / "model.dxf", tmp_path / "model.dwg",
                                     env={}, timeout=2, nonplot=(), ready=forbidden)


def test_verified_library_image_is_task_local_and_never_replaces_checks(private_tools, monkeypatch):
    import os
    from cad_skill_core._file_image import FileImage

    library = private_tools / "libredwg-0.dll"
    raw = b"original" * (1 << 20)
    library.write_bytes(raw)
    meta = library.stat()
    monkeypatch.setitem(pins._BUNDLE, library.name, hashlib.sha256(raw).hexdigest())
    images = pins.LibraryChecks()
    with images.preparing():
        assert pins._image.get() is None
    with images.bind():
        assert isinstance(pins._image.get(), FileImage)
        assert _probe()["active_driver"] == "libredwg"
        writer = private_tools / "dxf2dwg.exe"
        assert pins.verified_cli(writer)
        with library.open("r+b") as file:
            file.seek(-1, 2)
            file.write(b"x")
        os.utime(library, ns=(meta.st_atime_ns, meta.st_mtime_ns))
        assert not pins.verified_cli(writer)
        assert _probe()["available_engines"] == ["acadsharp"]
        with monkeypatch.context() as m:
            m.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("damaged converter executed"))
            with pytest.raises(ValueError, match="校验失败"):
                libredwg.read_dwg(private_tools / "dwg2dxf.exe", private_tools / "input.dwg",
                                  private_tools / "output.dxf", env={}, timeout=2,
                                  ready=lambda: pytest.fail("announced start before validation"))
        library.write_bytes(raw)
        assert pins.verified_cli(writer)
        (private_tools / "unexpected.dll").write_bytes(b"x")
        assert not pins.verified_cli(writer)
    assert pins._image.get() is None
    images.clear()
    with images.bind():
        assert pins._image.get() is None


def test_conversion_signal_is_after_launch_and_failures_are_not_swallowed(tmp_path):
    import os
    import sys

    command = [sys.executable, "-I", "-B", "-c"]
    events = []
    options = dict(cwd=str(tmp_path), env=os.environ.copy(), timeout=10, ready=lambda: events.append(1))
    libredwg._run_checked(command+["pass"], **options)
    with pytest.raises(subprocess.CalledProcessError) as failed:
        libredwg._run_checked(command+["import sys;print('bad input',file=sys.stderr);sys.exit(9)"], **options)
    assert b"bad input" in failed.value.stderr and failed.value.returncode == 9
    with pytest.raises(subprocess.TimeoutExpired):
        libredwg._run_checked(command+["import time;time.sleep(20)"], **{**options, "timeout": 0.2})
    with pytest.raises(OSError):
        libredwg._run_checked([str(tmp_path / "absent.exe")], **options)
    assert events == [1, 1, 1]

    def stop():
        raise RuntimeError("abort")

    with pytest.raises(RuntimeError, match="abort"):
        libredwg._run_checked(command+["pass"], **{**options, "ready": stop})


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
