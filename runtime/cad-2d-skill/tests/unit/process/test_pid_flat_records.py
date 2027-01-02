"""Direct WCS extraction must preserve text placement, topology and port order."""

from __future__ import annotations

import json
from pathlib import Path

import ezdxf
import pytest

from cad_skill_core.process import netlist as pn


@pytest.mark.parametrize("rotation", [0., 31., -90.])
def test_flat_lines_and_rotated_text_match_drawing_in_order(tmp_path: Path, rotation: float):
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    block = doc.blocks.new("PUMP")
    block.add_circle((0., 0.), 6.)
    msp.add_blockref("PUMP", (0., 0.)).add_attrib("TAG", "P-10", (0., 8.))
    # Both endpoints of one line touch the same component. The component
    # must appear once in the net without coalescing its two distinct ports.
    for a, b in [((-6., 0.), (6., 0.)), ((22., 0.), (90., 0.))]:
        msp.add_line(a, b, dxfattribs={"layer": "PIPE"})
    msp.add_text("PL-102-DN80", dxfattribs={"insert": (35., 2.), "rotation": rotation})
    path = tmp_path / "flat.dxf"
    doc.saveas(path)
    assert pn._try_fast_load_ascii_pid_dxf(path) is not None
    reference = pn.extract_pid_netlist(ezdxf.readfile(path))
    actual = pn.extract_pid_netlist(path)
    assert json.dumps(actual) == json.dumps(reference)
    assert actual["nets"][0]["attached_component_ids"] == ["comp_1"]
    assert len(actual["components"][0]["ports"]) == 2
    assert json.dumps(pn.verify_pid_netlist(actual)) == json.dumps(pn.verify_pid_netlist(reference))


def test_repeated_port_keeps_first_occurrence_and_two_port_rule():
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    doc.blocks.new("PUMP").add_circle((0., 0.), 6.)
    valve = doc.blocks.new("CHECK_VALVE")
    valve.add_lwpolyline([(-5., -4.), (5., 0.), (-5., 4.)], close=True)
    valve.add_line((5., -4.), (5., 4.))
    msp.add_blockref("PUMP", (0., 0.)).add_attrib("ROLE", "SOURCE", (0., 9.))
    msp.add_blockref("CHECK_VALVE", (50., 0.), dxfattribs={"xscale": -1.})
    msp.add_blockref("PUMP", (100., 0.)).add_attrib("ROLE", "SINK", (100., 9.))
    msp.add_line((6., 0.), (45., 0.), dxfattribs={"layer": "PIPE"})
    msp.add_line((55., 0.), (94., 0.), dxfattribs={"layer": "PIPE"})
    graph = pn.extract_pid_netlist(doc)
    cv = next(c for c in graph["components"] if c["kind"] == "check_valve")
    a, b = cv["ports"]
    before = pn.verify_pid_netlist(graph)
    assert before["counts_by_code"]["CHECK_VALVE_DIRECTION_CONFLICT"] == 1
    duplicate = {**a, "xy": b["xy"]}
    cv["ports"] = [a, duplicate, b]
    assert json.dumps(pn.verify_pid_netlist(graph)) == json.dumps(before)
    cv["ports"] = [a, duplicate]
    assert pn.verify_pid_netlist(graph)["counts_by_code"]["CHECK_VALVE_DIRECTION_CONFLICT"] == 0
