"""Readable dimensions on scaled civil drawings are still quantitative claims."""
import ezdxf
import pytest

from cad_skill_core.inspection.legacy_audit import audit_legacy_dxf
from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance


@pytest.mark.parametrize("label,measured,factor,passes", [
    ("20×100=2000", 2000, 50, True),
    ("69×150=10350", 10350, 75, True),
    ("7 x 0.3 = 2.1", 2.1, 1, True),
    ("19×100=2000", 2000, 50, False),
    ("20×100=2001", 2001, 50, False),
    ("20×100=2000", 2001, 50, False),
    ("20×100=2000", 100, 1, False),
    ("6001", 6000, 75, False),
    ("6000", 6000, 75, True),
    ("6000", 6000.3, 75, True),
    ("6000.0", 6000.3, 75, False),
])
def test_spacing_or_literal_agrees_with_actual_measurement(tmp_path, label, measured, factor, passes):
    drawing = ezdxf.new("R2018", setup=True)
    drawing.units = 4
    model = drawing.modelspace()
    end = (measured / factor, 0)
    model.add_line((0, 0), end)
    dim = model.add_linear_dim(
        base=(0, 8), p1=(0, 0), p2=end, text=label,
        override={"dimlfac": float(factor)},
    )
    dim.render()
    path = tmp_path / "scaled.dxf"
    drawing.saveas(path)
    audit = audit_legacy_dxf(path)
    tampered = any(i.code == "TAMPERED_DIMENSION_TEXT" for i in audit.issues)
    assert tampered is (not passes)
    report = run_unified_acceptance(path, tier="delivery", run_native_delivery=False)
    row = report["checks_by_id"]["geometry_and_dimension_truth"]
    issues = row["evidence"]["dimension_geometry_mismatches"]
    assert (row["status"] == "passed") is passes, issues
    if not passes:
        assert not report["delivery_allowed"]
        assert issues


def test_formal_override_precision_independent_from_legacy_and_project_tolerances(tmp_path):
    import json

    doc = ezdxf.new("R2018", setup=True)
    doc.units = 4
    model = doc.modelspace()
    model.add_line((0, 0), (100, 0))
    model.add_linear_dim(base=(0, 8), p1=(0, 0), p2=(100, 0), text="101").render()
    drawing = tmp_path / "nominal.dxf"
    doc.saveas(drawing)
    assert run_unified_acceptance(drawing, tier="light")["status"] == "passed"
    loose = tmp_path / "quality.json"
    loose.write_text(json.dumps({"schema": "cad-drawing-quality/v1",
                                 "dimensions": {"absolute_mm": 50, "relative": 0}}), encoding="utf8")
    for rules in (None, loose):
        result = run_unified_acceptance(drawing, tier="delivery", quality_rules=rules, run_native_delivery=False)
        assert result["checks_by_id"]["geometry_and_dimension_truth"]["status"] == "failed"
        assert not result["delivery_allowed"]
