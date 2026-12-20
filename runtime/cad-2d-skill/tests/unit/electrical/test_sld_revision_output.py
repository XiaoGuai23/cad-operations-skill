"""Revisions of a large SLD must preserve editable entities and the stage journal."""
from __future__ import annotations

from copy import deepcopy

import ezdxf
import pytest

from cad_skill_core.electrical import diagram_engine as de


def _spec():
    return {
        "sheet": {"width_mm": 2250, "height_mm": 841},
        "title": "给水泵站电气主接线图",
        "title_block": {"图号": "SLD-101"},
        "voltage_levels": [
            {"name": "10kV", "bus": "单母线", "feeders": [f"风机⌀{i}" for i in range(130)]},
        ],
    }


def _stream(path):
    return path.read_bytes().split(b"\nENTITIES\n", 1)[1].split(b"\n  0\nENDSEC", 1)[0]


def _compare_live(spec, tmp_path, *, mutate=None, font=None):
    journal = []
    live = de.draw_diagram(spec, stage_listener=lambda _, rec: journal.append(rec["key"]))
    revision = de.draw_diagram(spec)
    assert live.entities == revision.entities
    assert live.layout_plan.to_dict() == revision.layout_plan.to_dict()
    assert journal == [st["key"] for st in revision.stages]
    for a, b in zip(live.stages, revision.stages, strict=True):
        assert {k: v for k, v in a.items() if k != "elapsed_ms"} == {
            k: v for k, v in b.items() if k != "elapsed_ms"
        }
    if mutate:
        mutate(live)
        mutate(revision)
    # These paths are separate so that byte parity is checked independently.
    target, expected = tmp_path / "revision.dxf", tmp_path / "live.dxf"
    assert de.export_dxf(revision, target, unicode_font=font) == de.export_dxf(live, expected, unicode_font=font)
    assert _stream(target) == _stream(expected)
    assert b"EZDXF" not in target.read_bytes().upper()
    return target


def test_retitle_breaks_no_aliases_and_preserves_title_xdata(tmp_path):
    spec = _spec()
    first = de.draw_diagram(spec)
    handles = de.export_dxf(first, tmp_path / "old.dxf")
    handles[0] = "DEADBEEF"
    first.entities[0].data["x1"] = -123456
    first.stages[0]["basis"].clear()
    first.layout_plan.levels.clear()
    first.layers["WIRE"]["color"] = 5

    spec["title"] = "二期泵站 Φ20 ±0.000"
    spec["title_block"]["图号"] = "SLD-102"
    target = _compare_live(spec, tmp_path)
    doc = ezdxf.readfile(target)
    assert doc.layers.get("WIRE").color == 7
    texts = [e.dxf.text for e in doc.modelspace().query("TEXT") if e.has_xdata("CAD_TITLEBLOCK")]
    assert any("二期泵站" in s for s in texts) and "SLD-102" in texts
    assert "SLD-101" not in texts
    audit = doc.audit()
    assert not audit.errors and not audit.fixes


def test_body_edits_and_unicode_policy_reencode_stream(tmp_path):
    spec = _spec()
    before = _stream(_compare_live(spec, tmp_path))
    after = _stream(_compare_live(spec, tmp_path, font="test-unicode.ttf"))
    assert "⌀".encode() not in before and "⌀".encode() in after
    spec["voltage_levels"][0]["feeders"][3] = "备用泵 2#"
    changed = _stream(_compare_live(spec, tmp_path))
    assert "备用泵".encode() in changed and before != changed

    def edit(d):
        d.entities[0].data["x1"] = -0.0
        d.entities[4], d.entities[5] = d.entities[5], d.entities[4]
        d.entities[7].data["layer"] = "EDITED"
        d.text("新加回路", 0, 0)
    assert b"EDITED" in _stream(_compare_live(spec, tmp_path, mutate=edit))
    assert _stream(_compare_live(spec, tmp_path)) == changed


def test_edited_geometry_cannot_skip_validation_or_replace_existing_file(tmp_path):
    spec = _spec()
    d = de.draw_diagram(spec)
    dest = tmp_path / "protected.dxf"
    de.export_dxf(d, dest)
    original = dest.read_bytes()
    d.entities[0].data["y2"] = float("nan")
    with pytest.raises(ValueError, match="non-finite"):
        de.export_dxf(d, dest)
    assert dest.read_bytes() == original

    # Supplying a plan keeps its identity. No template or journal may replace it.
    plan = deepcopy(d.layout_plan)
    assert de.draw_diagram(spec, layout_plan=plan).layout_plan is plan
    spec["voltage_levels"][0]["feeders"][5] = ""
    with pytest.raises(ValueError, match="empty circuit"):
        de.draw_diagram(spec)


def test_mutating_an_audit_cannot_turn_a_failure_into_a_pass(tmp_path):
    from cad_skill_core.electrical import sld

    path = tmp_path / "outside.dxf"
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    msp.add_line((0, 0), (100, 0), dxfattribs={"layer": "BUS"})
    msp.add_line((50, 0), (50, 50), dxfattribs={"layer": "WIRE"})
    msp.add_circle((50, 51), 1, dxfattribs={"layer": "EQUIP"})
    msp.add_lwpolyline(
        [(-5, -5), (105, -5), (105, 60), (-5, 60)], close=True, dxfattribs={"layer": "FRAME"},
    )
    msp.add_text("TAG", height=2, dxfattribs={"layer": "TEXT", "insert": (150, 20)})
    doc.saveas(path)
    result = sld.audit_electrical_sld(path)
    assert result["status"] == "failed" and result["out_of_bounds_count"] == 1
    expected = deepcopy(result)
    checks = result["containment_checks"]
    checks["passed"] = True
    checks["out_of_frame_entity_count"] = 0
    for item in checks.values():
        if isinstance(item, list):
            item.clear()
    result["layer_counts"]["BUS"] = result["type_counts"]["LINE"] = 900
    result["fault_badge_checks"]["texts"].append("K1")
    assert sld.audit_electrical_sld(path) == expected
