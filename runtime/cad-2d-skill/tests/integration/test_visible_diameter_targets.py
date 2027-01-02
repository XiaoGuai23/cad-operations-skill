"""Diameter targets in flange views must establish the full plotted size and count."""
import json

import ezdxf
import pytest

from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance


def _check(tmp_path, doc, expected, *, relative=0, hidden_subject=False):
    path, rules = tmp_path / "flange.dxf", tmp_path / "quality.json"
    doc.saveas(path)
    rules.write_text(json.dumps({
        "schema": "cad-drawing-quality/v1",
        "dimensions": {"absolute_mm": 0.01, "relative": relative, "minimum_count": 1},
    }), encoding="utf8")
    original = path.read_bytes()
    base = run_unified_acceptance(path, run_native_delivery=False)
    if hidden_subject:
        assert base["status"] == "failed" and not base["delivery_allowed"]
        style = base["workflow"]["inspection"]["engineering_style"]
        assert "HIDDEN_SUBJECT" in {entry["code"] for entry in style["issues"]}
    else:
        assert base["status"] == "passed"
    report = run_unified_acceptance(path, quality_rules=rules, run_native_delivery=False)
    assert path.read_bytes() == original
    check = report["checks_by_id"]["drawing_quality"]
    assert report["status"] == check["status"] == expected, check["evidence"]
    return check["evidence"]


@pytest.mark.parametrize("factor,relative,delta,expected", [
    (1, 0, 0.010, "passed"), (1, 0, 0.016, "failed"),
    (2, 0, -0.010, "passed"), (2, 0, -0.016, "failed"),
    (1, 0.001, 0.140, "passed"), (1, 0.001, 0.160, "failed"),
])
def test_concentric_linear_diameter_measures_the_entire_span(tmp_path, factor, relative, delta, expected):
    doc = ezdxf.new("R2010", units=4)
    msp = doc.modelspace()
    msp.add_circle((0, 0), 23 / factor)
    rim = msp.add_circle((0, 0), (140 + delta) / (2 * factor))
    msp.add_linear_dim(
        base=(0, 90), p1=(-70 / factor, 0), p2=(70 / factor, 0), dimstyle="Standard",
        text="%%c140", override={"dimlfac": factor},
    ).render()
    evidence = _check(tmp_path, doc, expected, relative=relative)
    if expected == "failed":
        issue, = evidence["findings"]
        assert issue["code"] == "DIAMETER_DIM_CIRCLE_MISMATCH"
        assert issue["circle_handle"] == rim.dxf.handle
        assert issue["delta"] == pytest.approx(abs(delta))
        assert str(140 + delta) in issue["message_zh"]


def test_side_view_diameter_can_reference_a_plotted_edge(tmp_path):
    doc = ezdxf.new("R2010", units=4)
    msp = doc.modelspace()
    msp.add_circle((0, 100), 70)
    msp.add_circle((0, 100), 23)
    msp.add_line((-70, 0), (70, 0))
    msp.add_linear_dim(base=(0, -10), p1=(-70, 0), p2=(70, 0), dimstyle="Standard", text="%%c140").render()
    _check(tmp_path, doc, "passed")


def test_two_plausible_rims_are_not_a_unique_target(tmp_path):
    doc = ezdxf.new("R2010", units=4)
    msp = doc.modelspace()
    rims = [msp.add_circle((0, 0), r) for r in (69.996, 70.004)]
    msp.add_linear_dim(base=(0, -10), p1=(-70, 0), p2=(70, 0), dimstyle="Standard", text="%%c140").render()
    evidence = _check(tmp_path, doc, "pending_confirmation")
    issue, = evidence["pending"]
    assert issue["code"] == "ambiguous_radial_target"
    assert issue["candidates"] == [c.dxf.handle for c in rims]


@pytest.mark.parametrize("diameter,hidden,expected", [
    (20.01, False, "passed"), (20.012, False, "failed"), (20, True, "failed"),
])
def test_grouped_diameter_has_one_tolerance_for_the_full_visible_hole(tmp_path, diameter, hidden, expected):
    doc = ezdxf.new("R2010", units=4)
    msp = doc.modelspace()
    msp.add_circle((0, 0), 70)
    msp.add_circle((-40, 0), 10)
    msp.add_circle((40, 0), diameter / 2, dxfattribs={"invisible": int(hidden)})
    msp.add_diameter_dim(center=(-40, 0), mpoint=(-30, 0), text="2×%%c20", dimstyle="Standard").render()
    evidence = _check(tmp_path, doc, expected)
    if expected == "failed":
        issue, = evidence["findings"]
        assert issue["code"] == "GROUP_CALLOUT_COUNT_MISMATCH"
        assert issue["actual_circle_count"] == 1


@pytest.mark.parametrize("case", ["invisible", "off", "frozen", "nonplot", "transparent", "arc"])
def test_hidden_radial_carrier_cannot_supply_the_measurement(tmp_path, case):
    doc = ezdxf.new("R2010", units=4)
    msp = doc.modelspace()
    layer = doc.layers.add("BORE")
    attrs = {"layer": "BORE"}
    if case == "arc":
        target = msp.add_arc((0, 0), 23, -45, 45, dxfattribs=attrs)
        msp.add_radius_dim(center=(0, 0), mpoint=(23, 0), dimstyle="Standard").render()
    else:
        target = msp.add_circle((0, 0), 23, dxfattribs=attrs)
        msp.add_diameter_dim(center=(0, 0), mpoint=(23, 0), dimstyle="Standard").render()
    if case == "off":
        layer.off()
    elif case == "frozen":
        layer.freeze()
    elif case == "nonplot":
        layer.dxf.plot = 0
    elif case == "transparent":
        target.transparency = 1
    else:
        target.dxf.invisible = 1
    evidence = _check(tmp_path, doc, "failed", hidden_subject=True)
    assert evidence["findings"][0]["code"] == "ORPHAN_RADIAL_DIMENSION"


@pytest.mark.parametrize("hide", ["none", "circle", "nested_ref", "array_layer"])
def test_visible_group_count_includes_only_plotted_array_members(tmp_path, hide):
    doc = ezdxf.new("R2010", units=4)
    msp = doc.modelspace()
    layer = doc.layers.add("HIDDEN")  # A visible hidden-line layer is still plotted.
    msp.add_circle((0, 0), 6)
    hole = doc.blocks.new("HOLE").add_circle((0, 0), 6)
    ref = doc.blocks.new("PATTERN").add_blockref("HOLE", (0, 0))
    msp.add_blockref("PATTERN", (30, 0), dxfattribs={
        "layer": "HIDDEN", "column_count": 3, "column_spacing": 30,
    })
    msp.add_diameter_dim(center=(0, 0), mpoint=(6, 0), text="4×%%c12", dimstyle="Standard").render()
    if hide == "circle":
        hole.dxf.invisible = 1
    elif hide == "nested_ref":
        ref.dxf.invisible = 1
    elif hide == "array_layer":
        layer.freeze()
    evidence = _check(tmp_path, doc, "passed" if hide == "none" else "failed")
    if hide != "none":
        issue, = evidence["findings"]
        assert issue["code"] == "GROUP_CALLOUT_COUNT_MISMATCH"
        assert issue["claimed_count"] == 4 and issue["actual_circle_count"] == 1
