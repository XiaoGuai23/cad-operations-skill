"""Failure paths must never publish a partially checked drawing."""
from copy import deepcopy
from pathlib import Path

import ezdxf
import pytest

from cad_skill_core import delivery_copy as delivery


def _dwg():
    return {
        "FILEHEADER": {"version": "AC1032", "security_type": 0, "vbaproj_address": 0},
        "Security": {"encr_size": 0}, "SummaryInfo": {"AUTHOR": "设计院", "LASTSAVEDBY": "王工"},
        "HEADER": {"TDUCREATE": [2460001, 100], "TDUUPDATE": [2460001, 2100],
                   "TDINDWG": [0, 2000], "CECOLOR": {"index": 256, "rgb": "c0000100"}},
        "OBJECTS": [{"handle": [0, 1, 15], "entity": "LINE", "end": [20.0, 0.0, 0.0]},
                    {"handle": [0, 1, 16], "object": "LAYER", "name": "粗实线", "color": 7},
                    {"handle": [0, 1, 17], "object": "DICTIONARYVAR", "strvalue": "项目样板"}],
    }


@pytest.mark.parametrize("section, key, change", [
    ("FILEHEADER", "security_type", 16), ("FILEHEADER", "security_type", 1),
    ("FILEHEADER", "vbaproj_address", 42), ("FILEHEADER", "version", "AC1027"),
    ("Security", "encr_size", 8), (0, "entity", "PROXY_ENTITY"), (1, "has_ds_data", 1),
])
def test_protected_or_unsupported_dwg_is_rejected(section, key, change):
    data = _dwg()
    delivery._check_dwg(data)
    part = data[section] if isinstance(section, str) else data["OBJECTS"][section]
    part[key] = change
    with pytest.raises(ValueError):
        delivery._check_dwg(data)


@pytest.mark.parametrize("section, key, change", [
    ("HEADER", "TDUCREATE", [2460001, 101]), ("HEADER", "TDUUPDATE", [2460001, 2101]),
    ("HEADER", "TDINDWG", [0, 1999]), ("HEADER", "CECOLOR", {"rgb": "c1000000"}),
    ("SummaryInfo", "AUTHOR", ""), ("SummaryInfo", "LASTSAVEDBY", ""),
    (0, "end", [20.1, 0.0, 0.0]), (1, "color", 5), (2, "strvalue", ""),
])
def test_unrelated_dwg_change_is_rejected(section, key, change):
    a = _dwg()
    b = deepcopy(a)
    delivery._check_properties(a, b, ())
    part = b[section] if isinstance(section, str) else b["OBJECTS"][section]
    part[key] = change
    with pytest.raises(ValueError):
        delivery._check_properties(a, b, ())


def test_no_fallback_to_native_cad_when_bundle_is_absent(monkeypatch, tmp_path):
    source = tmp_path / "test.dwg"
    source.write_bytes(b"AC1032" + bytes(100))
    monkeypatch.setattr(delivery.native_ops, "_find_libredwg_cli", lambda *args: None)
    monkeypatch.setattr(delivery.native_ops, "execute_native_cad_job",
                        lambda *a, **k: pytest.fail("Native CAD requested"))
    with pytest.raises(ValueError, match="Windows"):
        delivery.delivery_copy(source, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_changed_source_does_not_publish(monkeypatch, tmp_path):
    source = tmp_path / "file.dxf"
    ezdxf.new("R2018").saveas(source)
    real = delivery._prepare

    def concurrent_edit(*args):
        result = real(*args)
        source.write_bytes(b"Concurrent user edit")
        return result

    monkeypatch.setattr(delivery, "_prepare", concurrent_edit)
    with pytest.raises(ValueError, match="原图发生变化"):
        delivery.delivery_copy(source, tmp_path / "out")
    assert source.read_bytes() == b"Concurrent user edit"
    assert not (tmp_path / "out").exists()


def test_failed_readback_never_creates_output(monkeypatch, tmp_path):
    source = tmp_path / "file.dxf"
    # Empty input is now rejected before a copy can reach readback.
    doc = ezdxf.new("R2018")
    doc.modelspace().add_circle((0, 0), 10)
    doc.saveas(source)
    initial = source.read_bytes()

    def mismatch(before: Path, after: Path) -> None:
        assert before.read_bytes() == initial and after.read_bytes() != initial
        raise ValueError("回读失败")

    monkeypatch.setattr(delivery, "_verify_copy", mismatch)
    with pytest.raises(ValueError, match="回读失败"):
        delivery.delivery_copy(source, tmp_path / "out")
    assert list(tmp_path.iterdir()) == [source]
    assert source.read_bytes() == initial
