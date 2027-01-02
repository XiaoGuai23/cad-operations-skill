"""The in-memory SLD audit must read edits and preserve mixed primitive order."""

from __future__ import annotations

import json

import ezdxf
import pytest

from cad_skill_core.electrical import sld


def _sheet():
    doc = ezdxf.new("R2010")
    space = doc.modelspace()
    for name, a, b, c, d in (("BORDER", 0, 0, 260, 180), ("TITLE", 180, 4, 255, 26)):
        corners = [(a, b), (a, d), (c, d), (c, b), (a, b)]
        for p, q in zip(corners, corners[1:]):
            space.add_line(p, q, dxfattribs={"layer": name})
    wire, equipment = {"layer": "WIRE"}, {"layer": "EQUIP"}
    space.add_line((10, 125), (240, 125), dxfattribs={"layer": "BUS"})
    space.add_arc((4, 130), 2, 0, 180, dxfattribs=wire)
    space.add_lwpolyline([(11, 110), (11, 125), (12, 129)], dxfattribs=wire)
    space.add_lwpolyline([(5, 10), (8, 10), (7, 12)], dxfattribs=equipment)
    movable = space.add_line((180, 35), (185, 42), dxfattribs=equipment)
    for i in range(100):
        x = 15 + 2 * i
        space.add_line((x, 125), (x, 100), dxfattribs=wire)
        space.add_line((x, 100), (x, 90), dxfattribs=equipment)
        space.add_circle((x, 89), 1, dxfattribs=equipment)
    space.add_text("X", dxfattribs={**equipment, "insert": (70, 50)})
    space.add_arc((30, 120), 2, 0, 180, dxfattribs=wire)
    space.add_line((26, 120), (28, 120), dxfattribs=wire)
    space.add_line((190, 20), (192, 20), dxfattribs={"layer": "NOTES"})
    space.add_line((-5, 20), (1, 20), dxfattribs={"layer": "QA-REDLINE-DIAG"})
    space.add_line((-5, 21), (1, 21), dxfattribs={**wire, "invisible": 1})
    block = doc.blocks.new("CONTACT")
    block.add_line((0, 0), (5, 2))
    space.add_blockref(block.name, (140, 38), dxfattribs={"layer": "equip"})
    return doc, movable


@pytest.mark.parametrize("native", [False, True])
def test_mixed_in_memory_rows_survive_edits_and_match_scalar_containment(monkeypatch, native):
    if not native:
        monkeypatch.setattr(sld, "_sld_graph", None)
    doc, movable = _sheet()

    class Small:
        # A streaming modelspace has no size hint for batching.
        def modelspace(self):
            return (entity for entity in doc.modelspace())

    def audit():
        result = sld.audit_electrical_sld(doc)
        reference = sld.audit_electrical_sld(Small())
        assert result == reference
        assert json.dumps(result) == json.dumps(reference)
        return result

    initial = audit()
    movable.dxf.end = (190, 10)
    intrusion = audit()
    assert initial != intrusion
    movable.dxf.end = (265, 22)
    outside = audit()
    assert outside != intrusion
    movable.dxf.end = (185, 42)
    assert audit() == initial


def test_multi_primitive_mask_preserves_boundary_cases():
    pytest.importorskip("numpy")
    # Two segments from polylines, then independent LINEs on both title
    # edges and through its middle. The established clip includes contact
    # with either edge. Only the last LINE crosses the outer frame.
    segments = [(-1., 2., 3., 2.), (3., 3., 5., 3.), (2., 2., 5., 2.),
                (1., 4., 4., 4.), (5., 6., 10.001, 6.)]
    frame, title = (0., 0., 10., 10.), (2., 2., 6., 6.)
    baseline = sld._single_line_containment(segments[2:], frame, title)
    assert baseline == (1, 3)
    assert sld._single_line_containment(segments, frame, title, not_single=(0, 1)) == baseline
