"""Bus captions should not obscure conductors in the plot or the drafting journal."""
import os

import ezdxf
import pytest

from cad_skill_core.electrical import diagram_engine as de
from cad_skill_core.electrical.sld import audit_electrical_sld, generate_electrical_sld_bundle
from cad_skill_core.inspection.visual_gate import run_visual_containment_gate


def _spec():
    return {
        "title": "500kV 3/2断路器变电站主接线",
        "voltage_levels": [
            {"name": "500kV", "bus": "3/2接线", "conductor": "⌀120管母",
             "feeders": ["500kV进线1", "500kV进线2"], "transformers": ["1#主变", "2#主变"]},
            {"name": "220kV", "bus": "单母分段", "feeders": ["220kV出线1", "220kV出线2"]},
        ],
    }


@pytest.mark.parametrize("label", ["220kV进线1", "⌀120管母 Φ Ø ∅", "MW@i-l 1/'", "Aé\u2e7f\u2e80电"])
def test_caption_measurement_keeps_original_cell_widths(label):
    assert de._vis_units(label) == sum(
        0.95 if ord(c) >= 0x2E80 else (0.35 if c in " .,:;|!il1-'()" else 0.58) for c in label
    )
    assert de._cap_advance_units(label) == sum(
        1.45 if ord(c) >= 0x2E80 or c in "MW@" else
        0.48 if c in " .,:;|!il-'()/" else
        1.05 if c.isupper() or ord(c) > 127 else 0.8
        for c in label
    )


def test_large_coordinate_cache_keeps_signed_zero_and_live_edits(tmp_path):
    drawing = de.Diagram(420, 297)
    for i in range(8200):
        drawing.line(i + 0.125, 0.0, i + 0.875, -0.0, layer="支路")
    for index, x in enumerate((0.125, 0.125000000000001)):
        drawing.entities[0].data["x1"] = x
        out = tmp_path / f"lines-{index}.dxf"
        handles = de.export_dxf(drawing, out)
        model = ezdxf.readfile(out).modelspace()
        assert [e.dxf.handle for e in model] == handles
        assert model[0].dxf.start.x == x and model[-1].dxf.end.x == 8199.875
        assert model[-1].dxf.layer == "支路"
        assert out.read_bytes().count(b"\n 21\n-0.0\n") == 8200


def test_disk_audit_reads_new_labels_at_unchanged_size_and_timestamp(tmp_path):
    path = tmp_path / "layout.dxf"
    de.export_dxf(de.draw_diagram(_spec()), path, unicode_font="arialuni.ttf")
    expected = [("⌀120管母", 1)]
    assert audit_electrical_sld(path, expect_text=expected)["status"] == "passed"
    before = path.stat()
    old = path.read_bytes()
    new = old.replace("⌀120管母".encode(), "⌀150管母".encode())
    assert len(new) == len(old) and new != old
    path.write_bytes(new)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert audit_electrical_sld(path, expect_text=expected)["status"] == "failed"
    assert audit_electrical_sld(path, expect_text=[("⌀150管母", 1)])["status"] == "passed"


def test_coordinate_reuse_keeps_precision_and_does_not_reuse_a_prior_diagram(tmp_path):
    value = 0.123456789123456
    d = de.Diagram(320, 210)
    d.line(0.0, value, 10.0, 5.0)
    d.line(-0.0, value, 12.0, 5.0)
    d.circle(value, value, 5.0)
    for i in range(2):
        dest = tmp_path / f"draw-{i}.dxf"
        d.entities[0].data["x2"] = 20.0 + i
        handles = de.export_dxf(d, dest)
        checked = ezdxf.readfile(dest)
        assert not checked.audit().has_errors
        assert checked.entitydb[handles[0]].dxf.end.x == 20.0 + i
        assert checked.entitydb[handles[1]].dxf.start.y == value
        assert checked.entitydb[handles[2]].dxf.center.x == value
        assert "\n 10\n-0.0\n" in dest.read_text(encoding="utf8")


def test_bus_labels_leave_clearance_at_both_voltage_levels(tmp_path):
    recorded = []

    def record(d, stage):
        recorded.extend(dict(e.data) for e in d.entities[stage["start"]:stage["end"]])

    d = de.draw_diagram(_spec(), stage_listener=record)
    assert recorded == [e.data for e in d.entities]
    labels = [e for e in d.entities if e.kind == "text" and ("管母" in e.data["text"] or "段)" in e.data["text"])]
    assert len(labels) == 3
    for label in labels:
        x0, y0, x1, y1 = de._entity_bbox_in_diagram(label)
        nearby = [e.data for e in d.entities if e.kind == "line" and e.data["layer"] == "WIRE"
                  and de._rect_overlaps((x0, y0, x1, y1), de._entity_bbox_in_diagram(e), pad=0.45)]
        assert not nearby, (label.data, nearby)
        assert any(e.kind == "line" and e.data["layer"] == "BUS" and e.data["x1"] <= x0 <= x1 <= e.data["x2"]
                   and abs(e.data["y1"] + 4.2 - label.data["y"]) < 0.01 for e in d.entities)
    de.export_dxf(d, tmp_path / "panel.dxf")
    report = run_visual_containment_gate(tmp_path / "panel.dxf")
    assert report["status"] == "passed", report["violations"]


@pytest.mark.parametrize("layer", ["WIRE", "BUS"])
def test_visual_gate_reports_conductor_through_text_but_excludes_grazes(tmp_path, layer):
    doc = ezdxf.new("R2018")
    for name in ("TEXT", "WIRE", "BUS", "EQUIP"):
        doc.layers.add(name)
    m = doc.modelspace()
    label = m.add_text("500kV 管母", height=3.5, dxfattribs={"layer": "TEXT", "insert": (30, 30)})
    m.add_line((29, 15), (29, 60), dxfattribs={"layer": layer})
    m.add_line((20, 30), (60, 30), dxfattribs={"layer": layer})
    m.add_line((37, 20), (37, 60), dxfattribs={"layer": "0"})
    assert run_visual_containment_gate(doc)["status"] == "passed"
    offending = m.add_line((37, 15), (37, 60), dxfattribs={"layer": layer})
    report = run_visual_containment_gate(doc, emit_redline_dxf_path=tmp_path / "review.dxf")
    assert report["status"] == "failed"
    assert report["counts_by_code"]["TEXT_WIRE_OVERLAP"] == 1
    assert set(report["violations"][0]["handles"]) == {label.dxf.handle, offending.dxf.handle}
    assert (tmp_path / "review.dxf").is_file()
    assert run_visual_containment_gate(doc, check_text_overlap=False)["status"] == "passed"


def test_bundle_without_joint_cjk_and_diameter_coverage_fails_before_publication(tmp_path, monkeypatch):
    monkeypatch.setattr(de, "TTFont", None)
    with pytest.raises(ValueError, match=r"U\+2300"):
        generate_electrical_sld_bundle(_spec(), tmp_path)
    assert not list(tmp_path.glob("*.*"))


def test_title_and_date_fit_when_text_height_is_a_cap_height():
    diagram = de.Diagram(440, 317)
    spec = {**_spec(), "title_block": {"日期": "2026-12-13"}}
    de.draw_title_block(diagram, spec)
    data = {e.data["text"]: e.data for e in diagram.entities if e.kind == "text"}
    x, _, w, _ = de._resolve_titleblock_geometry(440, 317)
    title = data[spec["title"]]
    date = data["2026-12-13"]
    # Allow about 1.4 cap-heights per full-width glyph, 0.78 per digit.
    text_width = (9 * 1.4 + 8 * 0.78 + 0.4) * title["size"]
    assert title["x"] - text_width / 2 > x + 70
    assert title["x"] + text_width / 2 < x + w
    assert date["x"] + (8 * 0.78 + 2 * 0.47) * date["size"] < x + 70


def test_adjacent_feeder_labels_leave_space_for_chinese_glyphs():
    diagram = de.Diagram(440, 317)
    for i in range(2):
        de._place_bay_terminal_label(diagram, 80 + 16 * i, 55, f"35kV出线{i+1}", up=False, s=0.75, pitch_mm=16)
    one, two = [e.data for e in diagram.entities if e.kind == "text"]
    assert one["rotate"] == two["rotate"] == 0
    assert two["x"] - one["x"] - 0.5 * (one["size"] + two["size"]) * (2 * 1.4 + 5 * 0.78) >= 1.0
