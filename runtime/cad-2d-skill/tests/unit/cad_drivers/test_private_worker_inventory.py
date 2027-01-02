"""Synthetic private workers only. A status hint must never authorise execution."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
import sys
from types import SimpleNamespace

import pytest

from cad_skill_core.cad_drivers import offline_engines as offline

pytestmark = pytest.mark.skipif(os.name != "nt" or sys.version_info < (3, 12), reason="Embedded Windows only")


@pytest.fixture
def private(tmp_path, monkeypatch):
    from cad_skill_core.cad_drivers import _worker_inventory as inventory

    folder = tmp_path/"acadsharp"
    folder.mkdir()
    files = {}
    for name in offline._SHARP_FILES:
        raw = name.encode()*47
        (folder/name).write_bytes(raw)
        files[name] = hashlib.sha256(raw).hexdigest()
    monkeypatch.setattr(offline, "_BUNDLE_ROOT", tmp_path)
    monkeypatch.setattr(offline, "sys", SimpleNamespace(executable=str(tmp_path/"py/python.exe")))
    monkeypatch.setitem(sys.modules, offline.__package__+"._sharp_bundle", SimpleNamespace(FILES=files))
    inventory.shutdown()
    try:
        yield tmp_path, files, inventory
    finally:
        inventory.shutdown()


def _check_watch(root, module):
    assert offline.sharp_inventory_ready(root)
    if module._active is None:
        pytest.skip("Filesystem declined local read notifications")
    assert offline.sharp_inventory_ready(root)


def test_replace_and_in_place_writes_are_visible_before_close(private):
    root, files, inv = private
    folder = root/"acadsharp"
    for name in files:
        _check_watch(root, inv)
        member = folder/name
        raw = member.read_bytes()
        before = member.stat()
        with member.open("r+b", buffering=0) as writer:
            writer.write(b"?")
            assert not offline.sharp_inventory_ready(root)
        os.utime(member, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert not offline.sharp_inventory_ready(root)
        assert offline.sharp_worker() is None
        member.write_bytes(raw)
        _check_watch(root, inv)
        alternate = root/"new.bin"
        alternate.write_bytes(raw[:-1]+b"?")
        os.replace(alternate, member)
        assert not offline.sharp_inventory_ready(root)
        member.write_bytes(raw)
    assert offline.sharp_worker() == folder/"cad-convert.exe"


def test_replaced_directory_unlisted_member_or_changed_catalog(private):
    root, files, inv = private
    folder = root/"acadsharp"
    _check_watch(root, inv)
    folder.rename(root/"moved")
    folder.mkdir()
    assert not offline.sharp_inventory_ready(root)
    folder.rmdir()
    (root/"moved").rename(folder)
    _check_watch(root, inv)
    extra = folder/"newfile.dll"
    extra.write_bytes(b"new member")
    assert not offline.sharp_inventory_ready(root)
    extra.unlink()
    _check_watch(root, inv)
    old = files["cad-convert.exe"]
    files["cad-convert.exe"] = "0"*64
    assert not offline.sharp_inventory_ready(root)
    files["cad-convert.exe"] = old
    _check_watch(root, inv)
    (folder/"cad-convert.exe").unlink()
    assert not offline.sharp_inventory_ready(root)


def test_no_foreign_interpreter_no_invalid_catalog_and_fallback(private, monkeypatch):
    root, files, inv = private
    called = []
    def unavailable(*args):
        called.append(True)
        raise OSError("unsupported")
    monkeypatch.setattr(inv, "observe", unavailable)
    with monkeypatch.context() as patch:
        patch.setattr(offline.sys, "executable", str(root/"other.exe"))
        assert offline.sharp_inventory_ready(root)
        assert not called
    assert not offline.sharp_inventory_ready(root/"other")
    files["../stray"] = "0"*64
    assert not offline.sharp_inventory_ready(root)
    assert not called
    del files["../stray"]
    assert offline.sharp_inventory_ready(root) and called
    (root/"acadsharp"/"System.Memory.dll").write_bytes(b"changed")
    assert not offline.sharp_inventory_ready(root)


def test_concurrent_requests_and_timeout_release(private):
    root, _, inv = private
    _check_watch(root, inv)
    current = inv._active
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(pool.map(offline.sharp_inventory_ready, [root]*32))
    for thread in current.threads:
        thread.join(2)
        assert not thread.is_alive()
    assert not current.live()
    assert offline.sharp_inventory_ready(root)
    inv.shutdown()
    assert inv._active is None


def test_monitor_start_failure_releases_all_handles(private, monkeypatch):
    root, _, inv = private
    def fail(*args, **kwargs):
        raise RuntimeError("thread unavailable")
    monkeypatch.setattr(inv.Thread, "start", fail)
    assert offline.sharp_inventory_ready(root)
    assert inv._active is None
    f = root/"acadsharp"/"cad-convert.exe"
    temp = root/"temp.exe"
    temp.write_bytes(b"new")
    os.replace(temp, f)
    assert not offline.sharp_inventory_ready(root)
