"""Verify real conductor joins without closing intentional symbol openings."""
from itertools import pairwise

import ezdxf
import pytest

from cad_skill_core.electrical import diagram_engine as de
from cad_skill_core.inspection.legacy_audit import audit_legacy_dxf


def _gaps_along_lead(segments, *, horizontal, sign):
    """Positive means a break, negative means the adjacent wire runs overlap."""
    axis = 0 if horizontal else 1
    intervals = sorted(
        sorted((sign * a[axis], sign * b[axis]))
        for a, b in segments if a[1 - axis] == b[1 - axis] == 100
    )
    assert all(left < right for left, right in intervals)
    return [right[0] - left[1] for left, right in pairwise(intervals)]


@pytest.mark.parametrize("direction", ["up", "down", "left", "right", "pt-up", "pt-down"])
@pytest.mark.parametrize("scale,pitch", [(1.0, 40), (0.78, 24), (0.65, 6)])
def test_leads_meet_device_ports_but_preserve_symbol_openings(direction, scale, pitch):
    diagram = de.Diagram(420, 297)
    horizontal = direction in ("left", "right")
    sign = 1 if direction in ("up", "pt-up", "right") else -1
    if direction.startswith("pt"):
        de.draw_pt(diagram, 100, 100, s=scale, downward=sign < 0, pitch_mm=pitch)
        # The last interval crosses the winding symbol, outside the leads under test.
        expected = [0, 4.4 * 0.8 * scale, 0]
    else:
        if horizontal:
            de.draw_horizontal_feeder(diagram, 100, 100, "出线", direction, s=scale)
            breaker = 0.7
        else:
            de.draw_vertical_bay(diagram, 100, 100, "出线", direction, s=scale, pitch_mm=pitch)
            scale = min(scale, pitch / 13.5) if pitch < 13 else scale
            breaker = 0.75
        opening = 4.4 * 0.75 * scale
        expected = [0, opening, 0, 0, 3.6 * breaker * scale, 0, 0, opening, 0]
    lines = [
        ((d["x1"], d["y1"]), (d["x2"], d["y2"]))
        for e in diagram.entities if e.kind == "line" and (d := e.data)["layer"] == "WIRE"
    ]
    gaps = _gaps_along_lead(lines, horizontal=horizontal, sign=sign)
    if direction.startswith("pt"):
        assert len(gaps) == 4 and gaps[-1] > 0
        gaps = gaps[:-1]
    assert gaps == pytest.approx(expected, abs=1e-10)


@pytest.mark.parametrize("bus", ["单母线", "双母线", "单母分段"])
def test_generated_dxf_has_no_short_wire_gaps_and_still_reports_equipment_spacing(tmp_path, bus):
    diagram = de.draw_diagram({
        "title": "端点回归",
        "voltage_levels": [{"name": "110kV", "bus": bus, "feeders": 4, "pt": 2}],
    })
    target = tmp_path / "回路.dxf"
    de.export_dxf(diagram, target)
    doc = ezdxf.readfile(target)
    issues = audit_legacy_dxf(target).issues
    pairs = [
        tuple(sorted(doc.entitydb[h].dxf.layer for h in i.handles))
        for i in issues if i.code == "OPEN_CONTOUR_GAP"
    ]
    assert ("EQUIP", "EQUIP") in pairs
    assert ("WIRE", "WIRE") not in pairs
    for issue in issues:
        if issue.code == "OPEN_CONTOUR_GAP" and any(doc.entitydb[h].dxf.layer == "EQUIP" for h in issue.handles):
            assert "接线" in issue.suggestion_zh and "自动吸附闭合" not in issue.suggestion_zh
