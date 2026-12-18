"""Physical targets and plotted text must agree under opt-in dimension rules."""
import hashlib
import json

import ezdxf
import pytest

from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance


def _check(tmp_path, doc, *, default="passed"):
    drawing, rules = tmp_path / "part.dxf", tmp_path / "rules.json"
    doc.saveas(drawing)
    rules.write_text(json.dumps({
        "schema": "cad-drawing-quality/v1",
        "dimensions": {"absolute_mm": 0.01, "relative": 0, "minimum_count": 1},
    }), encoding="utf-8")
    before = hashlib.sha256(drawing.read_bytes()).digest()
    for rule in (None, rules, None):
        report = run_unified_acceptance(drawing, quality_rules=rule, run_native_delivery=False)
        if rule:
            quality = report["checks_by_id"]["drawing_quality"]
            assert report["status"] == quality["status"]
        else:
            assert "drawing_quality" not in report["checks_by_id"]
            assert report["status"] == default
    assert hashlib.sha256(drawing.read_bytes()).digest() == before
    return quality["status"], quality["evidence"]


def _linear(label="<>", *, unit=4, length=100, factor=1, start=0, end=None, offset=0, y=False):
    doc = ezdxf.new("R2010", units=unit)
    msp = doc.modelspace()
    def pt(x, off=0):
        return (off, x) if y else (x, off)
    msp.add_line(pt(start, offset), pt(length if end is None else end, offset))
    dim = msp.add_linear_dim(
        base=(10, 10), p1=pt(0), p2=pt(length), angle=90 if y else 0, text=label,
        dimstyle="Standard", override={"dimlfac": factor, "dimdec": 2, "dimdsep": 44},
    )
    dim.render()
    return doc, dim.dimension


@pytest.mark.parametrize("case", [
    "suppressed", "no_label", "invisible", "off_layer", "hidden_dimension", "unreadable", "two_labels",
])
def test_no_unique_printed_measurement_needs_confirmation(tmp_path, case):
    doc, dim = _linear(" " if case == "suppressed" else "<>")
    block = doc.blocks[dim.dxf.geometry]
    label = block.query("MTEXT").first
    if case == "no_label":
        block.delete_entity(label)
    elif case == "invisible":
        label.dxf.invisible = 1
    elif case == "off_layer":
        doc.layers.add("HIDE").off()
        dim.dxf.layer = "HIDE"
    elif case == "hidden_dimension":
        dim.dxf.invisible = 1
    elif case == "unreadable":
        label.text = "N/A"
    elif case == "two_labels":
        block.add_text("85")
    status, evidence = _check(tmp_path, doc)
    assert status == "pending_confirmation"
    assert evidence["pending"][0]["handle"] == dim.dxf.handle


def test_invisible_first_number_cannot_hide_a_wrong_printed_value(tmp_path):
    doc, dim = _linear()
    block = doc.blocks[dim.dxf.geometry]
    block.query("MTEXT").first.dxf.invisible = 1
    printed = block.add_text("85")
    status, evidence = _check(tmp_path, doc)
    assert status == "failed"
    assert evidence["findings"][0]["displayed_value"] == 85
    assert evidence["observations"]["dimensions"][0]["text_handles"] == [printed.dxf.handle]


@pytest.mark.parametrize("label,expected", [
    ("100,5", "failed"), ("100 mm", "passed"), ("100 cm", "pending_confirmation"),
    ("100 [2.00]", "pending_confirmation"), (r"\U+230085", "failed"),
])
def test_project_override_requires_a_complete_nominal(tmp_path, label, expected):
    doc, _ = _linear(label)
    assert _check(tmp_path, doc)[0] == expected


def test_decimal_comma_on_automatic_inch_conversion(tmp_path):
    doc, _ = _linear(unit=1, length=1, factor=25.4)
    status, evidence = _check(tmp_path, doc)
    assert status == "passed"
    assert evidence["observations"]["dimensions"][0]["rendered_value"] == 25.4


@pytest.mark.parametrize("y", [False, True])
def test_endpoint_tolerances_do_not_double_the_span_tolerance(tmp_path, y):
    doc, _ = _linear(y=y, start=-0.009, end=100.009)
    status, evidence = _check(tmp_path, doc)
    assert status == "failed"
    assert evidence["findings"][0]["delta"] == pytest.approx(0.018)
    assert evidence["findings"][0]["edge_handle"] == doc.modelspace().query("LINE").first.dxf.handle


@pytest.mark.parametrize("offset,status", [(0, "passed"), (200, "pending_confirmation")])
def test_vertical_dimension_requires_local_support(tmp_path, offset, status):
    doc, _ = _linear(y=True, offset=offset)
    assert _check(tmp_path, doc)[0] == status


@pytest.mark.parametrize("circular", [False, True])
@pytest.mark.parametrize("offset,expected", [(0, "passed"), (200, "pending_confirmation")])
def test_overall_dimension_can_use_two_corners_of_one_local_outline(tmp_path, circular, offset, expected):
    doc = ezdxf.new("R2010", units=4)
    msp = doc.modelspace()
    if circular:
        target = msp.add_circle((50, 50 + offset), 50)
    else:
        target = msp.add_lwpolyline(
            [(0, 20 + offset), (30, 20 + offset), (30, offset), (100, offset),
             (100, 50 + offset), (0, 50 + offset)], close=True,
        )
    msp.add_linear_dim(base=(0, -10), p1=(0, 0), p2=(100, 0), dimstyle="Standard",
                       text="%%c100" if circular else "100").render()
    status, evidence = _check(tmp_path, doc)
    assert status == expected
    assert evidence["observations"]["dimensions"][0]["outline_candidates"] == (
        [target.dxf.handle] if not offset else []
    )


@pytest.mark.parametrize("diameter", [False, True])
def test_nearby_circle_does_not_mask_incorrect_concentric_target(tmp_path, diameter):
    doc = ezdxf.new("R2010", units=4)
    msp = doc.modelspace()
    msp.add_circle((11, 0), 100)
    actual = msp.add_circle((0, 0), 101)
    add = msp.add_diameter_dim if diameter else msp.add_radius_dim
    add(center=(0, 0), mpoint=(100, 0), dimstyle="Standard").render()
    status, evidence = _check(tmp_path, doc)
    assert status == "failed"
    assert evidence["findings"][0]["circle_handle"] == actual.dxf.handle


@pytest.mark.parametrize("text", ["2×%%c20", "2×<>"])
def test_counted_diameter_keeps_a_local_target(tmp_path, text):
    doc = ezdxf.new("R2010", units=4)
    msp = doc.modelspace()
    msp.add_circle((0, 0), 10)
    msp.add_circle((50, 0), 10)
    msp.add_diameter_dim(center=(0, 0), mpoint=(10, 0), dimstyle="Standard", text=text).render()
    assert _check(tmp_path, doc)[0] == "passed"


def test_radial_definition_point_must_land_on_arc(tmp_path):
    doc = ezdxf.new("R2010", units=4)
    msp = doc.modelspace()
    msp.add_arc((0, 0), 100, 150, 210)
    msp.add_radius_dim(center=(0, 0), mpoint=(100, 0), dimstyle="Standard").render()
    assert _check(tmp_path, doc)[0] != "passed"


def test_angle_is_not_a_millimetre_measurement(tmp_path):
    doc = ezdxf.new("R2010", units=4)
    msp = doc.modelspace()
    msp.add_angular_dim_3p(
        base=(50, 50), center=(0, 0), p1=(100, 0), p2=(0, 100), dimstyle="Standard",
    ).render()
    status, evidence = _check(tmp_path, doc)
    assert status == "pending_confirmation"
    assert evidence["pending"][0]["code"] == "unsupported_dimension_type"
