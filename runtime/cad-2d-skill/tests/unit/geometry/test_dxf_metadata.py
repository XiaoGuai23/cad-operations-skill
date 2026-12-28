from datetime import datetime, timedelta, timezone
from pathlib import Path
import re

import ezdxf
import pytest
from ezdxf.tools.juliandate import juliandate

from cad_skill_core.dxf_metadata import save_dxf
from cad_skill_core.geometry.dxf_writer import save_dxf_deterministic
from cad_skill_core.revision.common import save_revision_candidate


@pytest.mark.parametrize("version", ["R12", "R2013", "R2018"])
def test_export_dates_and_round_trip(version, tmp_path, monkeypatch):
    monkeypatch.delenv("SOURCE_DATE_EPOCH", raising=False)
    doc = ezdxf.new(version)
    doc.modelspace().add_circle((1, 2), 3)
    out = tmp_path / "drawing.dxf"
    save_dxf(doc, out)
    assert b"EZDXF" not in out.read_bytes().upper()
    reopened = ezdxf.readfile(out)
    h = reopened.header
    raw = re.search(rb"\$TDCREATE\s+40\s+([\d.]+)", out.read_bytes())
    assert raw and abs(float(raw[1]) - juliandate(datetime.now())) < 5 / 86400
    if version != "R12":
        now = juliandate(datetime.now(timezone.utc).replace(tzinfo=None))
        assert abs(h["$TDUCREATE"] - now) < 5 / 86400
        assert abs(h["$TDUUPDATE"] - now) < 5 / 86400
    assert 0 <= h["$TDINDWG"] < 5 / 86400
    assert "_update_metadata" not in vars(doc)
    assert len(reopened.modelspace()) == 1
    audit = reopened.audit()
    assert not audit.errors and not audit.fixes


@pytest.mark.parametrize("version", ["R12", "R2018"])
def test_preserve_edit_history_and_custom_metadata(tmp_path, monkeypatch, version):
    monkeypatch.delenv("SOURCE_DATE_EPOCH", raising=False)
    doc = ezdxf.new(version)
    doc.header["$TDCREATE"] = 2456789.0
    doc.header["$TDUCREATE"] = 2456789.25
    doc.header["$TDINDWG"] = 0.25
    doc.ezdxf_metadata()["PROJECT"] = "user-value"
    edge = doc.modelspace().add_line((0, 0), (1, 2))
    edge.set_xdata("EZDXF", [(1000, "payload")])
    src = tmp_path / "original.dxf"
    out = tmp_path / "revision.dxf"
    doc.saveas(src)
    save_revision_candidate(ezdxf.readfile(src), out)
    assert b"BY_EZDXF" not in out.read_bytes()
    loaded = ezdxf.readfile(out)
    # ezdxf resets TDCREATE to the reading time, check the actual file.
    value = re.search(rb"\$TDCREATE\s+40\s+([\d.]+)", out.read_bytes())
    assert value and float(value[1]) == 2456789.0
    assert loaded.header["$TDINDWG"] == 0.25
    if version != "R12":
        assert loaded.header["$TDUCREATE"] == 2456789.25
    assert loaded.ezdxf_metadata()["PROJECT"] == "user-value"
    assert "EZDXF" in loaded.appids
    assert loaded.modelspace()[0].get_xdata("EZDXF")[0].value == "payload"


def test_elapsed_time_measured_from_new_document(tmp_path, monkeypatch):
    monkeypatch.delenv("SOURCE_DATE_EPOCH", raising=False)
    doc = ezdxf.new("R2018")
    start = datetime.now(timezone.utc) - timedelta(seconds=42)
    doc.ezdxf_metadata()["CREATED_BY_EZDXF"] = "test @ " + start.isoformat()
    doc.header["$TDCREATE"] = juliandate(start.astimezone().replace(tzinfo=None))
    path = tmp_path / "output.dxf"
    save_dxf_deterministic(doc, path)
    assert 42 <= ezdxf.readfile(path).header["$TDINDWG"] * 86400 < 47
    assert b"EZDXF" not in path.read_bytes().upper()


def test_failed_write_restores_document(tmp_path: Path, monkeypatch):
    doc = ezdxf.new()
    original = doc._update_metadata

    def fail(path):
        raise OSError("save error")

    monkeypatch.setattr(doc, "saveas", fail)
    with pytest.raises(OSError, match="save error"):
        save_dxf(doc, tmp_path / "failed.dxf")
    assert doc._update_metadata == original


def test_annotation_reload_keeps_original_local_date_and_duration(tmp_path, monkeypatch):
    from cad_skill_core.drawing_time_io import read_times
    from cad_skill_core.layout.annotations import _reload_document, _serialized

    monkeypatch.delenv("SOURCE_DATE_EPOCH", raising=False)
    src, dst = tmp_path / "source.dxf", tmp_path / "sheet.dxf"
    drawing = ezdxf.new("R2018")
    drawing.header["$TDCREATE"] = 2456869.0
    drawing.header["$TDUCREATE"] = 2456869.25
    drawing.header["$TDINDWG"] = 42 / 86400
    save_dxf(drawing, src)
    original = src.read_bytes()
    working = ezdxf.readfile(src)
    for _ in range(2):
        _reload_document(working, _serialized(working))
        assert working.filename is None
    save_dxf_deterministic(working, dst)
    assert read_times(dst) == read_times(src)
    assert src.read_bytes() == original
    raw = re.search(rb"\$TDCREATE\s+40\s+([\d.]+)", dst.read_bytes())
    assert raw and float(raw[1]) == 2456869.0
