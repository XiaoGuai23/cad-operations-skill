"""Direct SLD audit must inspect live edits and retain per-entity clip semantics."""
import ezdxf
import pytest

from cad_skill_core.electrical import sld


def _layer(name):
    return {"layer": name}


def _sheet():
    doc = ezdxf.new("R2010")
    for layer in ("FRAME", "TITLE", "EQUIP", "BUS", "WIRE", "TEXT", "EL-FAULT-BADGE"):
        doc.layers.add(layer)
    model = doc.modelspace()
    model.add_lwpolyline([(0, 0), (200, 0), (200, 150), (0, 150)], close=True, dxfattribs=_layer("FRAME"))
    model.add_lwpolyline([(160, 0), (200, 0), (200, 25), (160, 25)], close=True, dxfattribs=_layer("TITLE"))
    for i in range(270):
        x = 5 + 0.65 * i
        model.add_line((x, 80), (x, 85), dxfattribs=_layer("WIRE"))
    return doc, model


@pytest.mark.parametrize("layer", ["WIRE", "EQUIP", "BUS", "EL-FAULT-BADGE"])
def test_batch_and_scalar_containment_match_after_live_edit(layer, monkeypatch):
    if sld._np is None:
        pytest.skip("Vector backend unavailable")
    doc, model = _sheet()
    incursion = model.add_line((155, 18), (170, 18), dxfattribs=_layer(layer))
    overflow = model.add_line((-0.51, 80), (1, 80), dxfattribs=_layer(layer))
    # Legal at frame tolerance. Bounding box hits the title but the line misses its interior.
    model.add_line((-0.50, 70), (2, 70), dxfattribs=_layer(layer))
    model.add_line((155, 23), (165, 32), dxfattribs=_layer(layer))
    model.add_lwpolyline([(165, 8), (170, 8), (170, 11)], dxfattribs=_layer("EQUIP"))
    model.add_circle((1, 45), 2, dxfattribs=_layer("EQUIP"))

    def inspect():
        return sld.audit_electrical_sld(doc, labels_only=True)["containment_checks"]

    before = inspect()
    assert before["out_of_frame_entity_count"] == before["title_block_intrusion_count"] == 2
    incursion.translate(0, 30, 0)
    overflow.translate(1, 0, 0)
    after = inspect()
    assert after["out_of_frame_entity_count"] == after["title_block_intrusion_count"] == 1
    with monkeypatch.context() as m:
        m.setattr(sld, "_np", None)
        assert inspect() == after
        incursion.translate(0, -30, 0)
        overflow.translate(-1, 0, 0)
        assert inspect() == before


def test_nested_invisible_content_and_layer_zero_inheritance():
    doc, model = _sheet()
    inner = doc.blocks.new("子块")
    inner.add_line((0, 0), (7, 0))
    inner.add_line((0, 0), (0, 400), dxfattribs={"invisible": 1})
    outer = doc.blocks.new("组合")
    outer.add_blockref("子块", (0, 0))
    child = model.add_blockref("组合", (170, 15), dxfattribs=_layer("WIRE"))
    child.add_attrib("LABEL", "回路 ⌀12", (90, 50), dxfattribs={"height": 3})
    child.add_attrib("HIDDEN", "请勿计入", (130, 60), dxfattribs={"flags": 1})
    model.add_text("未显示", dxfattribs={"invisible": 1})
    model.add_blockref("组合", (0, 500), dxfattribs={"layer": "WIRE", "invisible": 1})
    report = sld.audit_electrical_sld(doc, labels_only=True, expect_text=[
        ("回路 ⌀12", 1), ("请勿计入", 0), ("未显示", 0),
    ])
    assert report["raw_entity_count"] == 273
    assert report["entity_count"] == 274
    assert report["type_counts"]["ATTRIB"] == 1
    assert report["layer_counts"]["WIRE"] == 272
    assert not report["failed_expectations"]
    assert report["containment_checks"]["title_block_intrusion_count"] == 1
    assert report["containment_checks"]["out_of_frame_entity_count"] == 0
    child.dxf.invisible = 1
    edited = sld.audit_electrical_sld(doc, labels_only=True)
    assert edited["entity_count"] == edited["raw_entity_count"] == 272
    assert edited["containment_checks"]["passed"]


def test_wire_segment_reuse_keeps_jumper_indices_and_order():
    doc = ezdxf.new()
    model = doc.modelspace()
    lines = [
        model.add_line((1, 0), (8, 0)),
        model.add_arc((10, 0), 2, 0, 180),
        model.add_line((12, 0), (18, 0)),
        model.add_lwpolyline([(18, 0, 1), (22, 0, 0), (28, 0, 0)], format="xyb"),
        model.add_line((28, 0), (28, 4)),
    ]
    original = sld._extract_wire_segments_with_jumpers(lines)
    reused = sld._extract_wire_segments_with_jumpers(lines, line_segments=[sld._line_segment(e) for e in lines])
    assert original == reused
    assert len(original[0]) == 6 and original[1] == {1, 3}
