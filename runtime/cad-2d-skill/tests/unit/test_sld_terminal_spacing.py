"""Terminal transformer spacing must preserve the requested sections and symbol identities."""
import ezdxf
import pytest

from cad_skill_core.electrical import diagram_engine as de
from cad_skill_core.electrical.sld import audit_electrical_sld


def _terminal_spec(topology, side, *, pt=2, sheet=(420, 297)):
    return {
        "title": "端点与符号回归",
        "sheet": {"width_mm": sheet[0], "height_mm": sheet[1]},
        "voltage_levels": [{
            "name": "110kV", "bus": topology, "orientation": side,
            "feeders": ["回路1", "回路2"], "pt": pt, "transformers": ["1#主变", "2#主变"],
        }],
    }


@pytest.mark.parametrize("topology", ["inner_bridge", "outer_bridge"])
@pytest.mark.parametrize("side", ["left", "right", "up", "down"])
def test_terminal_bridge_pt_and_transformer_remain_distinct_in_dxf(tmp_path, topology, side):
    diagram = de.draw_diagram(_terminal_spec(topology, side))
    target = tmp_path / "端点复核.dxf"
    handles = de.export_dxf(diagram, target)
    doc = ezdxf.readfile(target)
    report = audit_electrical_sld(target, visual_gate=True, expected_transformers=2)
    assert report["visual_gate"]["passed"], report["visual_gate"]["violations"]
    assert report["equipment_checks"]["detected_transformer_count"] == 2
    assert report["passed"], report["errors"]

    sections = sorted((e.dxf.start.x, e.dxf.end.x) for e in doc.modelspace().query("LINE") if e.dxf.layer == "BUS")
    branches = [s for s in diagram.stages if s["basis"].get("类型") == "终端主变压器回路"]
    assert len(branches) == len(sections) == 2
    for idx, (stage, (lo, hi)) in enumerate(zip(branches, sections), 1):
        objects = [doc.entitydb[h] for h in handles[stage["start"]:stage["end"]]]
        tap = objects[0]
        assert tap.dxftype() == "CIRCLE" and lo < tap.dxf.center.x < hi
        assert [e.dxf.text for e in objects if e.dxftype() == "TEXT"] == [f"{idx}#主变"]
        if side == "up":
            assert tap.dxf.center.x == pytest.approx((lo + hi) / 2)


@pytest.mark.parametrize("topology", [
    "single", "double", "sectionalized", "inner_bridge", "outer_bridge", "one_and_half",
])
@pytest.mark.parametrize("side", ["left", "right", "up", "down"])
def test_compact_terminal_preserves_title_block_and_drawn_labels(tmp_path, topology, side):
    spec = _terminal_spec(topology, side, sheet=(297, 210))
    diagram = de.draw_diagram(spec)
    target = tmp_path / "图框.dxf"
    de.export_dxf(diagram, target)
    report = audit_electrical_sld(target, expected_transformers=2, visual_gate=True)
    assert report["passed"], report["errors"]
    assert report["visual_gate"]["passed"]
    assert diagram.layout_plan.constraints_verified
    assert (diagram.width, diagram.height) == (297, 210)


@pytest.mark.parametrize("count", [3, 4])
@pytest.mark.parametrize("sheet", [(297, 210), (420, 297)])
def test_terminal_label_stays_left_of_next_winding_without_pt(count, sheet):
    spec = _terminal_spec("sectionalized", "left", pt=0, sheet=sheet)
    spec["voltage_levels"][0]["transformers"] = count
    diagram = de.draw_diagram(spec)
    branches = [s for s in diagram.stages if s["basis"].get("类型") == "终端主变压器回路"]
    assert len(branches) == count
    previous_end = 0
    for idx, stage in enumerate(branches, 1):
        entities = diagram.entities[stage["start"]:stage["end"]]
        left = min(e.data["x"] - e.data["r"] for e in entities if e.kind == "circle")
        label, = [e.data for e in entities if e.kind == "text"]
        assert label["text"] == f"{idx}#主变"
        assert left > previous_end
        # These four characters span at least four cap heights in the sample PDF.
        previous_end = label["x"] + 4 * label["size"]


@pytest.mark.parametrize("topology", ["single", "double", "sectionalized"])
@pytest.mark.parametrize("count", [3, 4])
def test_dense_downward_taps_stay_in_order_on_their_sections(tmp_path, topology, count):
    spec = _terminal_spec(topology, "down", sheet=(297, 210))
    spec["voltage_levels"][0]["transformers"] = count
    diagram = de.draw_diagram(spec)
    taps = [
        diagram.entities[stage["start"]].data["x"]
        for stage in diagram.stages if stage["basis"].get("类型") == "终端主变压器回路"
    ]
    assert len(taps) == count and taps == sorted(set(taps))
    sections = diagram.layout_plan.levels[0].sections
    for idx, x in enumerate(taps):
        section_no = 1 if topology == "sectionalized" and idx >= (count + 1) // 2 else 0
        lo, hi = sections[section_no]
        assert lo < x < hi
    target = tmp_path / "编号.dxf"
    de.export_dxf(diagram, target)
    report = audit_electrical_sld(target, expected_transformers=count, visual_gate=True)
    assert report["passed"], report["errors"]
