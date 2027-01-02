"""A cold SLD batch must hash exactly what it parses before publishing it."""

from __future__ import annotations

from collections import OrderedDict
import hashlib
from types import SimpleNamespace

import pytest

from cad_skill_core.electrical import sld


def _bytes(layer: bytes) -> bytes:
    return (
        b"  0\nSECTION\n  2\nENTITIES\n"
        b"  0\nLINE\n  5\nA\n330\n17\n100\nAcDbEntity\n  8\n" + layer +
        b"\n100\nAcDbLine\n 10\n0.0\n 20\n0.0\n 30\n0.0\n 11\n4.0\n 21\n3.0\n 31\n0.0"
        b"\n  0\nENDSEC\n  0\nEOF\n"
    )


@pytest.mark.parametrize("busy", [False, True])
def test_same_metadata_requires_digest_match_and_immutable_input(monkeypatch, busy):
    monkeypatch.setattr(sld, "_FAST_SLD_CACHE", OrderedDict())
    monkeypatch.setattr(sld, "_READONLY_DXF_CACHE", OrderedDict())
    monkeypatch.setattr(sld, "_SLD_OVERLAP_BYTES", 1)
    raw, edit = _bytes(b"WIRE"), _bytes(b"TEXT")
    identity = ("sample", len(raw), 0, 0)
    if busy:
        sld._SLD_DIGEST_SLOT.acquire()
    try:
        assert sld._read_sld_bytes(raw, identity)[1]["layer_counts"] == {"WIRE": 1}
        assert sld._read_sld_bytes(edit, identity)[1]["layer_counts"] == {"TEXT": 1}
        for data in raw, edit:
            key = (*identity, hashlib.sha256(data).hexdigest())
            assert key in sld._FAST_SLD_CACHE
        doc = object()
        sld._READONLY_DXF_CACHE[(*identity, hashlib.sha256(raw).hexdigest())] = doc
        assert sld._read_sld_bytes(raw, identity) == (doc, None)
        assert sld._read_sld_bytes(edit, identity)[1]["layer_counts"] == {"TEXT": 1}
    finally:
        if busy:
            sld._SLD_DIGEST_SLOT.release()


def test_unavailable_worker_uses_serial_digest(monkeypatch):
    def unavailable(*args):
        raise RuntimeError("thread quota exhausted")

    monkeypatch.setattr(sld, "_FAST_SLD_CACHE", OrderedDict())
    monkeypatch.setattr(sld, "_READONLY_DXF_CACHE", OrderedDict())
    monkeypatch.setattr(sld, "_SLD_OVERLAP_BYTES", 1)
    monkeypatch.setattr(sld.ThreadPoolExecutor, "submit", unavailable)
    raw = _bytes(b"WIRE")
    identity = ("sample", len(raw), 0, 0)
    assert sld._read_sld_bytes(raw, identity)[1]["layer_counts"] == {"WIRE": 1}
    assert list(sld._FAST_SLD_CACHE) == [(*identity, hashlib.sha256(raw).hexdigest())]


@pytest.mark.parametrize("threshold", [1, 1 << 20])
def test_mismatched_stat_size_cannot_publish_or_use_a_snapshot(monkeypatch, threshold):
    monkeypatch.setattr(sld, "_FAST_SLD_CACHE", OrderedDict())
    monkeypatch.setattr(sld, "_READONLY_DXF_CACHE", OrderedDict())
    monkeypatch.setattr(sld, "_SLD_OVERLAP_BYTES", threshold)
    raw = _bytes(b"WIRE")
    identity = ("sample", len(raw), 0, 0)
    key = (*identity, hashlib.sha256(raw).hexdigest())
    with pytest.raises(ValueError, match="changed while reading"):
        sld._read_sld_bytes(raw[:-1], identity)
    assert not sld._FAST_SLD_CACHE
    assert sld._read_sld_bytes(raw, identity)[1]["layer_counts"] == {"WIRE": 1}
    assert sld._try_fast_parse_ascii_sld(raw[:-1], key) is None


def test_failed_digest_never_publishes_and_releases_worker_slot(monkeypatch):
    def failing_digest(raw):
        raise RuntimeError("test hash failed")

    monkeypatch.setattr(sld, "_FAST_SLD_CACHE", OrderedDict())
    monkeypatch.setattr(sld, "_READONLY_DXF_CACHE", OrderedDict())
    monkeypatch.setattr(sld, "_SLD_OVERLAP_BYTES", 1)
    raw = _bytes(b"WIRE")
    with monkeypatch.context() as patch:
        patch.setattr(sld, "hashlib", SimpleNamespace(sha256=failing_digest))
        with pytest.raises(RuntimeError, match="test hash failed"):
            sld._read_sld_bytes(raw, ("sample", len(raw), 0, 0))
    assert not sld._FAST_SLD_CACHE
    assert not sld._SLD_DIGEST_SLOT.locked()


def test_length_change_rejects_only_unstable_read_and_accepts_next_save(monkeypatch, tmp_path):
    monkeypatch.setattr(sld, "_FAST_SLD_CACHE", OrderedDict())
    monkeypatch.setattr(sld, "_READONLY_DXF_CACHE", OrderedDict())
    monkeypatch.setattr(sld, "_SLD_OVERLAP_BYTES", 1)
    path = tmp_path / "sheet.dxf"
    path.write_bytes(_bytes(b"WIRE"))
    before = sld.dxf_file_stat_key(path)
    path.write_bytes(_bytes(b"EQUIP"))
    with monkeypatch.context() as patch:
        patch.setattr(sld, "dxf_file_stat_key", lambda _: before)
        with pytest.raises(ValueError, match="changed while reading"):
            sld.audit_electrical_sld(path)
    assert not sld._FAST_SLD_CACHE
    sld.audit_electrical_sld(path)
    assert len(sld._FAST_SLD_CACHE) == 1
    assert next(iter(sld._FAST_SLD_CACHE.values()))["layer_counts"] == {"EQUIP": 1}
