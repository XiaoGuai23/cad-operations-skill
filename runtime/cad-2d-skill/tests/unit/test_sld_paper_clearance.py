"""Clearances measured in millimetres on plotted electrical sheets."""
import json

import ezdxf
import pytest

from cad_skill_core.electrical import diagram_engine as de
from cad_skill_core.electrical.sld import audit_electrical_sld


def _sheet(tmp_path, bus, orientation, size=(297, 210)):
    spec = {
        "title": "端点与符号回归",
        "sheet": {"width_mm": size[0], "height_mm": size[1]},
        "voltage_levels": [{
            "name": "110kV", "bus": bus, "orientation": orientation,
            "feeders": ["回路1", "回路2"], "transformers": ["1#主变", "2#主变"], "pt": 2,
        }],
    }
    d = de.draw_diagram(spec)
    path = tmp_path / "审图.dxf"
    handles = de.export_dxf(d, path)
    doc = ezdxf.readfile(path)
    assert [e.dxf.handle for e in doc.modelspace()] == list(handles)
    return doc.modelspace()


@pytest.mark.parametrize("sheet", [(210, 210), (297, 210), (420, 297)])
def test_right_drawing_number_rule_stops_at_the_left_table(sheet):
    d = de.Diagram(*sheet)
    de.draw_title_block(d, {"title_block": {"班级": "电气", "制图": "张三"}})
    x, y, width, height = de._resolve_titleblock_geometry(*sheet)
    divider = x + 70 * width / 130
    rows = [e.data for e in d.entities if e.kind == "line" and e.data["y1"] == e.data["y2"]]
    # The left table has four 8-unit rows. Only the right panel uses an 18-unit row.
    split = next(e for e in rows if e["y1"] == pytest.approx(y + 18 * height / 52))
    assert split["x1"] == pytest.approx(divider)
    assert split["x2"] == pytest.approx(x + width)
    for offset in [8, 16, 24]:
        line = next(e for e in rows if e["y1"] == pytest.approx(y + offset * height / 52))
        assert (line["x1"], line["x2"]) == pytest.approx((x, divider))
    labels = [e.data for e in d.entities if e.kind == "text" and e.data["text"] in {"班级", "电气", "制图", "张三"}]
    assert len(labels) == 4
    for label in labels:
        for line in rows:
            if min(line["x1"], line["x2"]) <= label["x"] <= max(line["x1"], line["x2"]):
                assert abs(label["y"] - line["y1"]) > 0.75 * label["size"]


@pytest.mark.parametrize("bus", ["single", "double", "sectionalized", "inner_bridge"])
@pytest.mark.parametrize("direction", ["left", "right"])
def test_horizontal_chinese_exit_labels_clear_the_printed_frame(tmp_path, bus, direction):
    model = _sheet(tmp_path, bus, direction)
    labels = [e for e in model.query("TEXT") if e.dxf.text in {"回路1", "回路2"}]
    assert len(labels) == 2
    for e in labels:
        align, point, _ = e.get_placement()
        # Two CJK advances and a digit. Text height is cap height in DXF.
        width = 3.6 * e.dxf.height
        x0 = point.x - {0: 0, 1: 0.5, 2: 1}[e.dxf.halign] * width
        assert x0 > 18.25 and x0 + width < 297 - 18.25, (e.dxf.text, align, x0, width)


@pytest.mark.parametrize("sheet", [(297, 210), (420, 297)])
@pytest.mark.parametrize("bus,direction,caption,advance", [
    ("one_and_half", "left", "110kV", 4.0),
    ("one_and_half", "up", "110kV", 4.0),
    ("inner_bridge", "up", "110kV (I段)", 7.6),
    ("outer_bridge", "up", "110kV (I段)", 7.6),
])
def test_bus_caption_leaves_space_for_numeric_and_section_glyphs(
    tmp_path, sheet, bus, direction, caption, advance
):
    model = _sheet(tmp_path, bus, direction, sheet)
    label, = [e for e in model.query("TEXT") if e.dxf.text == caption]
    _, point, _ = label.get_placement()
    half_width = advance * label.dxf.height / 2
    margin = 0.7 * label.dxf.height
    for line in model.query("LINE"):
        a, b = line.dxf.start, line.dxf.end
        if a.x != b.x or line.dxf.layer not in {"WIRE", "BUS", "EQUIP"}:
            continue
        if min(a.y, b.y) <= point.y + margin and max(a.y, b.y) >= point.y - margin:
            assert abs(a.x - point.x) > half_width + 0.1, (caption, line.dxf.handle)


@pytest.mark.parametrize("side", ["left", "right"])
@pytest.mark.parametrize("scale", [0.5, 0.85, 1.0])
@pytest.mark.parametrize("short_lead", [False, True])
def test_end_label_stays_above_the_outgoing_arrow_wing(side, scale, short_lead):
    d = de.Diagram(420, 297)
    draw = de._draw_horizontal_disconnector_only_feeder if short_lead else de.draw_horizontal_feeder
    draw(d, 200, 140, "回路1", side, scale)
    text = d.entities[-1].data
    assert text["align"] == ("right" if side == "left" else "left")
    wing = d.entities[-3].data
    assert wing["layer"] == "WIRE" and wing["y2"] > wing["y1"]
    # Test the sloping segment where it meets the text's nearest vertical edge.
    t = (text["x"] - wing["x1"]) / (wing["x2"] - wing["x1"])
    top = wing["y1"] + max(0.0, min(t, 1.0)) * (wing["y2"] - wing["y1"])
    assert text["y"] - 0.85 * text["size"] > top + 0.15


@pytest.mark.parametrize("levels", [2, 3])
@pytest.mark.parametrize("paper", [(297, 210), (420, 297)])
def test_dense_substation_captions_clear_their_lines_and_sheet(tmp_path, levels, paper):
    from cad_skill_core.inspection.visual_gate import run_visual_containment_gate

    feeders = [f"{i}#城东高新工业园主供出线回路" if levels == 3 else f"馈线回路{i}" for i in range(1, 19)]
    rows = [{"name": "110kV", "bus": "single", "feeders": ["进线1", "进线2"], "transformers": 2}]
    if levels == 3:
        rows.append({"name": "35kV", "bus": "sectionalized", "feeders": ["联络1", "联络2"], "transformers": 2})
    rows.append({"name": "10kV", "bus": "sectionalized", "feeders": feeders})
    diagram = de.draw_diagram({"title": "站内馈线", "voltage_levels": rows,
                               "sheet": {"width_mm": paper[0], "height_mm": paper[1]}})
    path = tmp_path / "多级出线.dxf"
    de.export_dxf(diagram, path)
    gate = run_visual_containment_gate(path)
    assert gate["passed"], gate["violations"]
    report = audit_electrical_sld(path)
    bands = json.loads(json.dumps(report["connectivity_checks"]))["bus_band_counts"]
    assert len(bands) == levels
    assert all(a["band_y_mm"] > b["band_y_mm"] for a, b in zip(bands, bands[1:]))
    assert bands[-1]["section_feeder_counts"] == [9, 9]
    assert bands[-1]["feeder_breaker_branch_count"] == 18
    model = ezdxf.readfile(path).modelspace()
    labels = [e for e in model.query("TEXT") if e.dxf.text in feeders]
    assert sorted(e.dxf.text for e in labels) == sorted(feeders)
    for label in labels:
        assert label.dxf.rotation == 90 and label.dxf.height >= 1.20
        _, center, _ = label.get_placement()
        # Independent DXF cap-height estimate. Each Chinese character
        # occupies about 1.40 cap heights even when rotated by 90 degrees.
        extent = label.dxf.height * sum(1.40 if ord(c) > 127 else 0.78 for c in label.dxf.text)
        assert center.y - 0.5 * extent > 18.6
        tips = [line.dxf.start.y for line in model.query("LINE") if line.dxf.layer == "WIRE"
                and abs(line.dxf.start.x - center.x) < 1e-6
                and line.dxf.end.x != line.dxf.start.x and line.dxf.end.y > line.dxf.start.y]
        assert tips and center.y + 0.5 * extent < min(tips) - 0.35


@pytest.mark.parametrize("up", [True, False])
def test_vertical_terminal_caption_uses_the_full_chinese_advance(up):
    diagram = de.Diagram(297, 210)
    tip = 161 if up else 49
    de._place_bay_terminal_label(diagram, 67, tip, "工业园供电十五号线", up=up, s=.5, pitch_mm=5)
    row = diagram.entities[-1].data
    half = 1.40 * len(row["text"]) * row["size"] / 2
    assert row["rotate"] == 90
    assert abs(row["y"] - tip) - half > 0.35
    assert row["y"] - half > 18.6 and row["y"] + half < 210 - 18.6


@pytest.mark.parametrize("obstacle_x", [59.0, 101.0])
def test_caption_at_a_section_end_checks_wires_just_outside_the_bus(obstacle_x):
    d = de.Diagram(297, 210)
    d.line(60, 96, 100, 96, "BUS")
    for x in (80.0, obstacle_x):
        d.line(x, 96, x, 113, "WIRE")
    de._draw_bus_captions(d, [("10kV (II段)", 60.0, 100.0, 100.2)])
    text = d.entities[-1].data
    assert 60 < text["x"] < 100
    assert text["size"] >= 2.5
    for x in (80.0, obstacle_x):
        assert abs(text["x"] - x) - 4.2 * text["size"] > 0.45


@pytest.mark.parametrize("width,height,count", [
    (297, 210, 3), (297, 210, 15), (297, 210, 18), (297, 210, 19), (297, 210, 24),
    (420, 297, 3), (420, 297, 9), (420, 297, 10),
])
def test_section_feeders_do_not_share_a_transformer_tap_or_lose_breakers(tmp_path, width, height, count):
    feeders = [f"馈线回路{i + 1}" for i in range(count)]
    spec = {
        "sheet": {"width_mm": width, "height_mm": height},
        "voltage_levels": [
            {"name": "110kV", "bus": "single", "feeders": ["进1", "进2"], "transformers": 2},
            {"name": "10kV", "bus": "sectionalized", "feeders": feeders},
        ],
    }
    path = tmp_path / "支路检查.dxf"
    diagram = de.draw_diagram(spec)
    de.export_dxf(diagram, path)
    checked = audit_electrical_sld(path, visual_gate=True)
    assert checked["passed"], checked["errors"]
    band = checked["connectivity_checks"]["bus_band_counts"][-1]
    assert band["section_feeder_counts"] == [(count + 1) // 2, count // 2]
    assert band["feeder_branch_count"] == band["feeder_breaker_branch_count"] == count
    model = ezdxf.readfile(path).modelspace()
    low_y = min(e.dxf.start.y for e in model.query("LINE") if e.dxf.layer == "BUS")
    taps = [e.dxf.start for e in model.query("LINE") if e.dxf.layer == "WIRE"
            and e.dxf.start.y == low_y and e.dxf.end.y < low_y]
    inputs = [e.dxf.end for e in model.query("LINE") if e.dxf.layer == "WIRE"
              and e.dxf.end.y == low_y and e.dxf.start.y > low_y]
    assert len(taps) == count + 2 and len(inputs) == 2  # Include the two ends of the section tie.
    assert all(abs(b.x - a.x) >= 3.50 for a in inputs for b in taps)
    assert all(abs(b.x - a.x) >= 3.50 for idx, a in enumerate(taps) for b in taps[idx + 1:])
    assert all(sum(e.dxf.text == text for e in model.query("TEXT")) == 1 for text in feeders)


def test_middle_voltage_feeder_caption_clears_the_incoming_transformer():
    levels = [
        {"name": "110kV", "bus": "single", "feeders": ["进线1", "进线2"], "transformers": 2},
        {"name": "35kV", "bus": "sectionalized", "feeders": ["联络1", "联络2"], "transformers": 2},
        {"name": "10kV", "bus": "sectionalized", "feeders": ["一号工业园出线", "二号工业园出线"]},
    ]
    diagram = de.draw_diagram({"sheet": {"width_mm": 420, "height_mm": 297}, "voltage_levels": levels})
    labels = [e.data for e in diagram.entities if e.kind == "text" and e.data["text"].startswith("联络")]
    assert len(labels) == 2
    for row in labels:
        for e in diagram.entities:
            if e.kind == "circle" and e.data["r"] > 1:
                x_gap = abs(e.data["x"] - row["x"]) - 1.8 * row["size"]
                y_gap = abs(e.data["y"] - row["y"]) - 0.8 * row["size"]
                assert max(x_gap, y_gap) > e.data["r"] + .35


def test_feed_spacing_leaves_assigned_device_positions_alone():
    # PT and reactive devices occupy the last slots. A PT on a transformer
    # connection does not require unrelated feeder or shunt repositioning.
    bays = [68.0, 84.5, 101.0, 117.5, 134.0]
    assert de._space_section_bays((48, 154), bays, [101.0], 2) == bays
    moved = de._space_section_bays((48, 154), bays, [84.5], 2)
    assert moved[2:] == bays[2:]
    assert 48 < moved[0] < moved[1] < 101
    assert all(abs(x - 84.5) >= 4 for x in moved[:2])


@pytest.mark.parametrize("count", [9, 10])
@pytest.mark.parametrize("levels", [2, 3])
def test_transformer_clearance_preserves_earthing_symbols_on_a3(count, levels):
    rows = [{"name": "110kV", "bus": "single", "feeders": ["进1", "进2"], "transformers": 2}]
    if levels == 3:
        rows.append({"name": "35kV", "bus": "sectionalized", "feeders": ["联络1", "联络2"], "transformers": 2})
    rows.append({"name": "10kV", "bus": "sectionalized", "feeders": [f"出线{i}" for i in range(count)]})
    d = de.draw_diagram({"sheet": {"width_mm": 420, "height_mm": 297}, "voltage_levels": rows})
    bays = [s for s in d.stages if s["group"] == "10kV" and "-bay-" in s["key"]]
    assert len(bays) == count
    _assert_ground_bars(d, bays)


def _assert_ground_bars(d, bays):
    for stage in bays:
        # The earth symbol consists of three concentric horizontal bars with
        # decreasing widths. Isolator bars alone do not satisfy this check.
        bars = {}
        for e in d.entities[stage["start"]:stage["end"]]:
            line = e.data
            if e.kind == "line" and line["layer"] == "EQUIP" and line["y1"] == line["y2"]:
                center = round((line["x1"] + line["x2"]) / 2, 6)
                bars.setdefault(center, []).append((line["y1"], abs(line["x2"] - line["x1"])))
        ground, = [group for group in bars.values() if len(group) == 3]
        top, middle, bottom = [length for _, length in sorted(ground, reverse=True)]
        assert [top, middle] == pytest.approx([3 * bottom, 2 * bottom])


@pytest.mark.parametrize("width,count,transformers", [
    (420, 8, 2), (594, 14, 2), (841, 22, 2), (841, 26, 4), (3756, 125, 4),
])
def test_upward_feeder_avoids_transformer_without_losing_ground_switches(width, count, transformers):
    labels = [f"110kV出线{i + 1}" for i in range(count)]
    rows = [
        {"name": "220kV", "bus": "双母线", "feeders": ["高压进线"], "transformers": transformers, "pt": 2},
        {"name": "110kV", "bus": "双母线", "feeders": labels, "transformers": transformers, "pt": 2},
        {"name": "10kV", "bus": "单母分段", "feeders": ["馈线1", "馈线2"]},
    ]
    d = de.draw_diagram({"sheet": {"width_mm": width, "height_mm": 841}, "voltage_levels": rows})
    stages = [s for s in d.stages if s["group"] == "110kV" and "-bay-" in s["key"]]
    assert len(stages) == count + 2  # Assigned PTs remain at the end.
    captions = [next(e.data for e in d.entities[s["start"]:s["end"]] if e.kind == "text") for s in stages]
    assert [r["text"] for r in captions[:count]] == labels
    assert min(b["x"] - a["x"] for a, b in zip(captions, captions[1:])) >= 13.0
    _assert_ground_bars(d, stages[:count])


@pytest.mark.parametrize("width,height", [(297, 210), (420, 297)])
@pytest.mark.parametrize("count", [2, 18])
def test_small_symbol_scale_does_not_shrink_clear_horizontal_labels(tmp_path, width, height, count):
    from cad_skill_core.inspection.visual_gate import run_visual_containment_gate

    feeders = [f"{i + 1}#城东高新工业园主供出线回路" for i in range(count)]
    spec = {
        "sheet": {"width_mm": width, "height_mm": height},
        "voltage_levels": [
            {"name": "110kV", "bus": "single", "feeders": ["进线1", "进线2"], "transformers": 2},
            {"name": "35kV", "bus": "sectionalized", "feeders": ["联络1", "联络2"], "transformers": 2},
            {"name": "10kV", "bus": "sectionalized", "feeders": feeders},
        ],
    }
    emitted = []

    def observe(d, stage):
        emitted.extend(e.data.copy() for e in d.entities[stage["start"]:stage["end"]] if e.kind == "text")

    diagram = de.draw_diagram(spec, stage_listener=observe)
    assert emitted == [e.data for e in diagram.entities if e.kind == "text"]
    dst = tmp_path / "中文馈线字高.dxf"
    de.export_dxf(diagram, dst)
    text = [e.dxf for e in ezdxf.readfile(dst).modelspace().query("TEXT") if e.dxf.text.strip()]
    assert min(t.height for t in text) >= 1.5
    assert all(t.height >= 1.8 for t in text if "主变" in t.text or t.text.startswith("进线"))
    assert {t.text for t in text if t.text in feeders} == set(feeders)
    assert run_visual_containment_gate(dst)["passed"]


def test_pt_caption_can_use_available_pitch_without_encroaching_on_busy_bays():
    diagram = de.Diagram(297, 210)
    de.draw_pt(diagram, 100, 91, "PT1", s=0.5, pitch_mm=16)
    clear = diagram.entities[-1].data
    de.draw_pt(diagram, 130, 91, "PT1", s=0.5, pitch_mm=4)
    dense = diagram.entities[-1].data
    assert clear["size"] >= 1.8
    assert dense["size"] <= 1.45


@pytest.mark.parametrize("up", [False, True])
def test_close_to_frame_does_not_force_larger_text_onto_ground_bars_or_arrows(up):
    diagram = de.Diagram(297, 210)
    de.draw_pt(diagram, 97, 160.25 if up else 49.75, "PT1", s=0.5, downward=not up)
    assert diagram.entities[-1].data["size"] == pytest.approx(1.45)
    de._place_bay_terminal_label(
        diagram, 121, 189.9 if up else 20.1, "出线", up=up, s=0.4, pitch_mm=20,
    )
    assert diagram.entities[-1].data["size"] == pytest.approx(1.24)


def test_compact_transformer_caption_respects_next_winding_and_legacy_calls():
    diagram = de.Diagram(297, 210)
    for right in (None, 110.0, 130.0):
        de.draw_transformer(diagram, 100, 120, "1#主变", s=0.4, label_right=right)
    labels = [e.data for e in diagram.entities if e.kind == "text"]
    assert [label["size"] for label in labels] == pytest.approx([1.24, 1.24, 1.8])
    assert all({k: v for k, v in label.items() if k != "size"} ==
               {k: v for k, v in labels[0].items() if k != "size"} for label in labels)
