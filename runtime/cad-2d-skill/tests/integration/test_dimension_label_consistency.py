"""A correct nominal cannot establish a plotted diameter, count or tolerance."""
import json

import ezdxf
import pytest

from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance


def _check(tmp_path, kind, raw, printed=None, **style):
    doc = ezdxf.new("R2010", units=4)
    msp = doc.modelspace()
    options = dict(dimstyle="Standard", text=raw, override={"dimdsep": 46, **style})
    if kind == "linear":
        msp.add_line((0, 0), (20, 0))
        dim = msp.add_linear_dim(base=(0, 10), p1=(0, 0), p2=(20, 0), **options)
    else:
        msp.add_circle((0, 0), 10)
        msp.add_circle((50, 0), 10)
        add = msp.add_diameter_dim if kind == "diameter" else msp.add_radius_dim
        dim = add(center=(0, 0), mpoint=(10, 0), **options)
    dim.render()
    if printed is not None:
        doc.blocks[dim.dimension.dxf.geometry].query("MTEXT").first.text = printed
    drawing, rules = tmp_path / "part.dxf", tmp_path / "quality.json"
    doc.saveas(drawing)
    rules.write_text(json.dumps({
        "schema": "cad-drawing-quality/v1",
        "dimensions": {"absolute_mm": 0.01, "relative": 0, "minimum_count": 1},
    }), encoding="utf-8")
    report = run_unified_acceptance(drawing, quality_rules=rules, run_native_delivery=False)
    check = report["checks_by_id"]["drawing_quality"]
    assert report["status"] == check["status"]
    return check


@pytest.mark.parametrize("kind,raw,printed,field", [
    ("diameter", "<>", "R20", "symbol"),
    ("radius", "<>", "%%c10", "symbol"),
    ("diameter", "R20", None, "symbol"),
    ("radius", "Φ10", None, "symbol"),
    ("diameter", "2×%%c20", "6×⌀20", "count"),
    ("diameter", "2×<>", "Ø20", "count"),
    ("diameter", "<>", "2×Ø20", "count"),
    ("diameter", "⌀20±0.1", "Φ20±2", "tolerance"),
    ("linear", "20±0.2", "20", "tolerance"),
    ("linear", "20+0.05/-0.02", "20+0.05/-0.2", "tolerance"),
    ("linear", "<>", "⌀20", "symbol"),
])
def test_hand_edited_semantics_cannot_pass_on_equal_numbers(tmp_path, kind, raw, printed, field):
    check = _check(tmp_path, kind, raw, printed)
    assert check["status"] == "failed"
    mismatch = next(i for i in check["evidence"]["findings"] if i["code"] == "dimension_label_conflict")
    assert field in mismatch["fields"]
    assert mismatch["handle"] and mismatch["text_handles"]


@pytest.mark.parametrize("kind,raw,printed,style", [
    ("diameter", "<>", None, {}),
    ("radius", "<>", None, {}),
    ("diameter", "2×<>", None, {}),
    ("diameter", "2×%%c20", "2xΦ20", {}),
    ("diameter", "⌀20%%p0.1", "Ø20 ±0.10", {}),
    ("diameter", "(Φ20)", None, {}),
    ("diameter", "<>±0.1", "⌀20±0.10", {}),
    ("linear", "%%c<>", "⌀20", {}),
    ("linear", "20+0.05/-0.02", "20 +0.050/-0.020", {}),
    ("linear", "20 (+0.05/-0.02)", "20 +.050/-.020", {}),
    ("linear", "<>", None, {"dimpost": "(<>)"}),
    ("linear", "<>", None, {"dimpost": "<> mm", "dimscale": 2}),
    ("linear", "<>", None, {"dimpost": "%%c<>", "dimlfac": 2}),
    ("linear", "<>", None, {"dimtol": 1, "dimtp": 0.1, "dimtm": 0.1}),
])
def test_equivalent_semantics_and_generated_styles_still_pass(tmp_path, kind, raw, printed, style):
    check = _check(tmp_path, kind, raw, printed, **style)
    assert check["status"] == "passed", check["evidence"]


def test_unreadable_display_needs_confirmation(tmp_path):
    check = _check(tmp_path, "diameter", "2×<>", "N/A")
    assert check["status"] == "pending_confirmation"


def test_dimpost_count_must_match_actual_circles(tmp_path):
    check = _check(tmp_path, "diameter", "<>", "6×Ø20", dimpost="6×<>")
    assert check["status"] == "failed"
    mismatch = next(i for i in check["evidence"]["findings"] if i["code"] == "GROUP_CALLOUT_COUNT_MISMATCH")
    assert mismatch["claimed_count"] == 6 and mismatch["actual_circle_count"] == 2
