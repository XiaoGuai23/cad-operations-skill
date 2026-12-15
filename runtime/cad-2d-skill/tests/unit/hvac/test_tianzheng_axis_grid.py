"""Differential coverage for orthogonal grids and binary column scoring."""

from __future__ import annotations

import random
import struct

import ezdxf
import pytest

from cad_skill_core.hvac import tianzheng_graph as graph
from cad_skill_core.hvac import tianzheng_proxy as proxy


def _plan(seed: int, *, missing_opening: bool = False):
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    layout = doc.modelspace()
    xs = [-6800.0, -1800.0, 3300.0, 9700.0]
    ys = [-4300.0, -300.0, 5975.0]
    rng = random.Random(seed)
    segments = []
    for offsets, stations in ((xs, ys), (ys, xs)):
        for idx, offset in enumerate(offsets):
            for start, end in zip(stations, stations[1:]):
                spans = [(start, end)]
                if idx == 1:
                    low = start + 1275.0
                    spans = [(start, low), (low + 850.0, end)]
                    if not missing_opening:
                        center = (offset, low) if offsets is xs else (low, offset)
                        layout.add_arc(center, 850, 0, 90, dxfattribs={"layer": "DOOR"})
                for a, b in spans:
                    for side in (offset - 90, offset + 90):
                        p, q = ((side, a), (side, b)) if offsets is xs else ((a, side), (b, side))
                        segments.append((p, q) if rng.random() < 0.5 else (q, p))
    rng.shuffle(segments)
    for p, q in segments:
        layout.add_line(p, q, dxfattribs={"layer": "WALL"})
    for text, xy in [("A12 办公", (-3200, -2300)), ("A12 机房", (1100, 2300)), ("DN300", (8000, 4300))]:
        layout.add_text(text, dxfattribs={"insert": xy})
    return doc


def _reference(doc, monkeypatch: pytest.MonkeyPatch, min_area: float = 1.0):
    with monkeypatch.context() as context:
        context.setattr(graph, "_paired_axis_walls", lambda *args: None)
        context.setattr(graph, "_planarize_axis_grid", lambda *args: None)
        return graph.build_tianzheng_bim_graph(doc, min_room_area_m2=min_area)


@pytest.mark.parametrize("seed", [1, 7, 16])
@pytest.mark.parametrize("min_area", [1.0, 20.0, 21.25, 100.0])
def test_shuffled_unequal_grid_preserves_full_half_edge_output(seed, min_area, monkeypatch) -> None:
    doc = _plan(seed)
    expected = _reference(doc, monkeypatch, min_area)
    seen = []
    for name in ("_paired_axis_walls", "_planarize_axis_grid"):
        original = getattr(graph, name)

        def track(*args, impl=original):
            result = impl(*args)
            assert result is not None
            seen.append(impl.__name__)
            return result

        monkeypatch.setattr(graph, name, track)
    result = graph.build_tianzheng_bim_graph(doc, min_room_area_m2=min_area)
    assert seen == ["_paired_axis_walls", "_planarize_axis_grid"]
    assert result == expected


@pytest.mark.parametrize("variant", ["courtyard", "boundary", "missing", "skew", "third_face"])
def test_ambiguous_layouts_match_general_geometry(variant, monkeypatch) -> None:
    doc = _plan(5, missing_opening=variant == "missing")
    layout = doc.modelspace()
    if variant == "courtyard":
        layout.add_text("中庭", dxfattribs={"insert": (8000, 4300)})
    elif variant == "boundary":
        layout.add_text("101 大厅", dxfattribs={"insert": (3305, 4300)})
    elif variant == "skew":
        layout.add_line((0, -300), (3300, 5000), dxfattribs={"layer": "WALL"})
    elif variant == "third_face":
        layout.add_line((3580, -4300), (3580, 5975), dxfattribs={"layer": "WALL"})
    assert graph.build_tianzheng_bim_graph(doc) == _reference(doc, monkeypatch)


@pytest.mark.parametrize("offset", range(8))
@pytest.mark.parametrize("z", [None, 3600.0])
def test_binary_column_pair_scan_matches_all_offsets_and_extreme_dimensions(offset, z, monkeypatch) -> None:
    prefix = b"\x88" * (24 + offset)
    record = (2300.5, -5400.0, *((z,) if z is not None else ()), 150.0, 2500.0, 0.0)
    sb = prefix + struct.pack(f"<{len(record)}d", *record)
    shifted = [sb, sb, b"\x00" * 48, sb[1:]]
    bounds = (-10000.0, -10000.0, 10000.0, 10000.0)
    result = proxy._scan_fallback_2d_point(shifted, bounds, max_col_dims=2)
    monkeypatch.setattr(proxy, "_column_pair_candidates", lambda *args: [])
    assert result == proxy._scan_fallback_2d_point(shifted, bounds, max_col_dims=2)
    assert result is not None and result[0] == record[:2]


def test_low_scoring_column_pair_does_not_hide_earlier_one_dimension_candidate(monkeypatch) -> None:
    sb = struct.pack("<4d", 7777.0, 6600.0, 250.0, 9000.0)
    sb += b"\x11" * 120 + struct.pack("<5d", 3500.0, 4800.0, 500.0, 500.0, 9999.0)
    bounds = (-10000.0, -10000.0, 10000.0, 10000.0)
    result = proxy._scan_fallback_2d_point([sb], bounds, max_col_dims=2)
    monkeypatch.setattr(proxy, "_column_pair_candidates", lambda *args: [])
    assert result == proxy._scan_fallback_2d_point([sb], bounds, max_col_dims=2)
    assert result is not None and result[0] == (7777.0, 6600.0)
