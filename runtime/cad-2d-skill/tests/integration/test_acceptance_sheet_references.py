"""Approved references are per job and must apply to both the source and final DWG."""
import hashlib
from pathlib import Path
import shutil

import ezdxf
import pytest

from cad_skill_core.inspection.sheet_references import SheetReferences
from cad_skill_core.inspection.unified_acceptance import (
    run_unified_acceptance, verify_acceptance_report_freshness,
)


def _new_part(tmp_path: Path):
    path = tmp_path / "part.dxf"
    doc = ezdxf.new("R2010")
    doc.units = 4
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (120, 0), (120, 60), (0, 60)], close=True)
    msp.add_linear_dim(base=(0, -15), p1=(0, 0), p2=(120, 0)).render()
    doc.saveas(path)
    baseline = tmp_path / "approved.dxf"
    shutil.copyfile(path, baseline)
    return path, baseline


def test_approved_sheet_is_checked_and_bound_to_report(tmp_path):
    source, baseline = _new_part(tmp_path)
    report = run_unified_acceptance(source, dimension_baseline=baseline, run_native_delivery=False)
    source_check = report["checks_by_id"]["sheet_references"]
    assert source_check["status"] == "passed"
    assert source_check["evidence"]["baseline_dimensions"] == 1
    assert source_check["evidence"]["drawing_sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert verify_acceptance_report_freshness(
        report, expected_target_dxf=source, expected_dimension_baseline=baseline,
    )["fresh"]
    alternate = tmp_path / "other.dxf"
    shutil.copyfile(baseline, alternate)
    assert not verify_acceptance_report_freshness(
        report, expected_target_dxf=source, expected_dimension_baseline=alternate,
    )["fresh"]
    baseline.write_bytes(baseline.read_bytes() + b"\n")
    assert not verify_acceptance_report_freshness(report, expected_target_dxf=source)["fresh"]


def test_same_count_wrong_location_blocks_generation(tmp_path):
    source, baseline = _new_part(tmp_path)
    doc = ezdxf.readfile(baseline)
    dim = doc.modelspace().query("DIMENSION")[0]
    dim.translate(0, 60, 0)
    doc.saveas(baseline)
    report = run_unified_acceptance(
        source, tier="delivery", dimension_baseline=baseline,
        driver_preference="opensource", delivery_output_dir=tmp_path / "published",
    )
    assert report["status"] == "failed"
    assert report["checks_by_id"]["sheet_references"]["status"] == "failed"
    assert report["checks_by_id"]["formal_dwg_pdf_delivery"]["evidence"]["blocked_before_export"]
    assert not (tmp_path / "published").exists()


def test_frame_or_baseline_cannot_be_the_drawing_being_checked(tmp_path):
    source, duplicate = _new_part(tmp_path)
    for values in ({"frame": source}, {"frame": duplicate}, {"dimension_baseline": source}):
        with pytest.raises(ValueError, match="independent|图框"):
            run_unified_acceptance(source, **values)


def test_dimension_sample_must_not_pass_as_the_finished_part(tmp_path):
    path = tmp_path / "annotation.dxf"
    doc = ezdxf.new("R2010", units=4)
    doc.modelspace().add_angular_dim_3p(
        base=(50, 50), center=(0, 0), p1=(100, 0), p2=(0, 100),
    ).render()
    doc.saveas(path)
    sample = run_unified_acceptance(path, tier="light", run_native_delivery=False)
    assert sample["checks_by_id"]["native_editability"]["status"] == "passed"
    delivery = run_unified_acceptance(path, tier="delivery", driver_preference="opensource")
    assert delivery["checks_by_id"]["native_editability"]["status"] == "failed"
    assert delivery["checks_by_id"]["formal_dwg_pdf_delivery"]["evidence"]["blocked_before_export"]


def test_dwg_readback_cannot_change_hidden_behind_saved_report(tmp_path, monkeypatch):
    from cad_skill_core import cad_cn
    source, baseline = _new_part(tmp_path)
    refs = SheetReferences(source, hashlib.sha256(source.read_bytes()).hexdigest(),
                           frame=None, dimension_baseline=baseline)
    dwg = tmp_path / "part.dwg"
    dwg.write_bytes(b"isolated conversion fixture")
    delivery = {"bound_files": {"delivered_dwg": {
        "path": str(dwg), "sha256": hashlib.sha256(dwg.read_bytes()).hexdigest(),
    }}}

    def changed_readback(path, scratch):
        assert path == dwg
        doc = ezdxf.readfile(source)
        doc.modelspace().delete_entity(doc.modelspace().query("DIMENSION")[0])
        return doc

    monkeypatch.setattr(cad_cn, "load", changed_readback)
    result = refs.readback(delivery)
    assert result["status"] == "failed"
    assert result["evidence"]["errors"]
    dwg.write_bytes(b"unbound content")
    with pytest.raises(ValueError, match="DWG"):
        refs.readback(delivery)
