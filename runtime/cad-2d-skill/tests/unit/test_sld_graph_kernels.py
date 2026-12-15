"""Check SLD geometry acceleration against independent exhaustive results."""

from __future__ import annotations

import numpy as np
import pytest

from cad_skill_core.electrical import sld


@pytest.fixture(params=["default", "numpy"])
def graph(request, monkeypatch):
    if request.param == "numpy":
        monkeypatch.setattr(sld, "_sld_graph", None)
    return sld


def test_box_sweeps_preserve_ties_and_inclusive_tolerance(graph):
    rng = np.random.default_rng(915)
    xy = rng.integers(-230, 230, size=(1240, 2)).astype(float)
    boxes = np.column_stack([xy, xy + rng.integers(0, 6, size=xy.shape)])
    boxes[:4] = [[0, 0, 0, 0], [1, -1, 2, 1], [0, 0, 0, 0], [1.000001, 0, 2, 1]]
    x0, y0, x1, y1 = boxes.T
    expected = (
        (x0[:, None] <= x1 + 1) & (x1[:, None] >= x0 - 1)
        & (y0[:, None] <= y1 + 1) & (y1[:, None] >= y0 - 1)
    )
    i, j = graph._candidate_pairs_from_bboxes_arr(boxes, 1.0)
    assert np.all(i < j)
    assert i.dtype == j.dtype == np.int32
    counts = np.zeros_like(expected, dtype=np.int32)
    np.add.at(counts, (i, j), 1)
    np.testing.assert_array_equal(counts, np.triu(expected, 1))

    a, b = boxes[::3], boxes[1::3]
    left, right = graph._bipartite_bbox_pairs_arr(a, b, 1.0)
    assert left.dtype == right.dtype == np.int32
    counts = np.zeros((len(a), len(b)), dtype=np.int32)
    np.add.at(counts, (left, right), 1)
    np.testing.assert_array_equal(counts, expected[::3, 1::3])


def test_prefix_sweep_keeps_long_device_and_honours_wide_fallback(graph):
    devices = np.array([[0, 5, 29, 9], [2, 2, 3, 3], [7, 8, 9, 9], [-80, 5, 9, 9]], dtype=float)
    leads = np.array([[29.1, 6, 29.1, 6], [9.1, 9.1, 9.1, 10]], dtype=float)
    i, j = graph._bipartite_bbox_pairs_arr(leads, devices, 0.25)
    assert sorted(zip(i, j)) == [(0, 0), (1, 0), (1, 2), (1, 3)]


def test_crossings_match_scalar_with_long_frame_duplicates_and_endpoint_touches(graph, monkeypatch):
    vertical = [(x, -2, x, 2) for x in range(1750)]
    segments = vertical + [
        (1749, 1.5, 0, 1.5), (1, 0, 0, 0), (0, 2, 8, 2), (100, 100, 100, 100),
        (5, 1.23456, 10, 1.23456), (7, -2, 7, 2), (8, 7, 10, 12),
    ]
    actual = graph.find_axis_crossings(segments)
    monkeypatch.setattr(graph, "_np", None)
    assert actual == graph.find_axis_crossings(segments)
    assert actual.count((7, 1.235)) == 2
    assert (0, 1.5) not in actual and (1749, 1.5) not in actual


def test_minimum_roots_with_duplicate_edges_isolates_and_initial_components(graph):
    initial = np.array([0, 0, 2, 3, 4, 4, 6, 7, 8, 9], dtype=np.int32)
    u = np.array([7, 5, 6, 1, 3, 6, 1, 7], dtype=np.int32)
    v = np.array([9, 6, 8, 3, 3, 4, 3, 2], dtype=np.int32)
    roots = graph._uf_roots_np(10, u, v, init_p=initial)
    np.testing.assert_array_equal(roots, [0, 0, 2, 0, 4, 4, 4, 2, 4, 2])
    np.testing.assert_array_equal(initial, [0, 0, 2, 3, 4, 4, 6, 7, 8, 9])
    assert graph._uf_roots_np(0, u[:0], v[:0]).size == 0


def test_terminal_masks_and_unsupported_buffer_fallback():
    wires = np.array([[0, 0, 3, 0], [8, 0, 2, 0], [1, 0, 1, 0], [9, 0, 9, 1]], dtype=float)
    geometry = np.array([[0, 0, 0, 0], [1.5, 0, 0.5, 0]], dtype=float)
    index = np.arange(len(wires), dtype=np.int32)
    clusters = np.zeros(len(wires), dtype=np.int32)
    starts = np.array([0], dtype=np.int32)
    sizes = np.array([2], dtype=np.int32)
    kinds = np.array([1, 2], dtype=np.int8)
    boxes = np.array([[0.0, -1, 9, 1]])
    tolerance_sq = 0.25
    expected = np.array([[1, 1, 1, 0], [1, 0, 1, 1]], dtype=bool)
    d = []
    for px, py in (wires[:, :2].T, wires[:, 2:].T):
        point = sld._pt_seg_dist2_np(px, py, *geometry[0])
        circle = np.maximum(0.0, np.hypot(px - 1.5, py) - 0.5) ** 2
        d.append(np.minimum(point, circle))
    np.testing.assert_array_equal([np.minimum(*d) <= tolerance_sq, d[0] <= d[1]], expected)
    native = sld._sld_graph
    if native is not None:
        args = wires, index, clusters, starts, sizes, kinds, geometry, boxes, 0.5
        result = native.terminal_masks(*args)
        np.testing.assert_array_equal(np.frombuffer(result, dtype=bool).reshape(2, -1), expected)
        assert native.terminal_masks(wires, index - 1, *args[2:]) is None
        assert native.terminal_masks(*args[:4], sizes + 1, *args[5:]) is None
        assert native.terminal_masks(*args[:7], boxes[:0], 0.5) is None
        assert native.roots(4, index, index + 1, None) is None
        assert native.roots(4, index, index[:-1], None) is None
        assert native.pairs(wires[:, :2].copy(), index, 1.0) is None
        assert native.crossings(wires.astype(np.float32)) is None
        assert native.crossings(wires[:, ::-1]) is None
        assert native.crossings(np.full_like(wires, np.nan)) is None


def test_root_compaction_accepts_excluded_components_and_empty_input():
    for roots in ([9, 1, 7, 1, 7, 4, 3], [4], []):
        a = np.array(roots, dtype=np.int32)
        labels, count = sld._compact_root_ids_np(a, 12)
        ref, inverse = np.unique(a, return_inverse=True)
        np.testing.assert_array_equal(labels, inverse)
        assert count == len(ref)


def test_contact_geometry_preserves_crossings_jumper_spans_and_circle_tangency():
    geom = np.array([
        [-5, 0, 5, 0], [0, -3, 0, 3], [0, 0, 0, 3], [5.25, 0, 5.25, 0],
        [4, 1.25, 1, 0], [4, 3.5, 1, 0], [4, 3.50001, 1, 0],
    ], dtype=float)
    kinds = np.array([1, 1, 1, 1, 2, 2, 2], dtype=np.int8)
    u, v = np.triu_indices(len(geom), k=1)
    u, v = u.astype(np.int32), v.astype(np.int32)
    prims = [
        ("seg", tuple(row)) if k == 1 else ("circle", tuple(row[:3]))
        for row, k in zip(geom, kinds)
    ]
    expected = np.array([sld._primitive_distance(prims[i], prims[j]) <= 0.25 for i, j in zip(u, v)])
    assert expected[0] and expected[1] and expected[2] and expected[3]
    assert expected[-3] and not expected[-2]
    wire_u = np.zeros(3, dtype=np.int32)
    wire_v = np.arange(1, 4, dtype=np.int32)
    jumper = np.array([True, False, False, False])
    native = sld._sld_graph
    if native is not None:
        contacts = native.contacts(geom, u, v, kinds, 0.25)
        np.testing.assert_array_equal(np.frombuffer(contacts, dtype=bool), expected)
        assert native.contacts(geom, u, v, kinds[:-1], 0.25) is None
        assert native.contacts(geom, u, v + 1, kinds, 0.25) is None
        assert native.contacts(geom, u, v, kinds * 3, 0.25) is None
        for jmp, t in ((None, 1), (jumper, 0)):
            masks = native.wire_masks(geom[:4], wire_u, wire_v, jmp, 0.3**2, 0.2**2, 0.45**2)
            np.testing.assert_array_equal(
                np.frombuffer(masks, dtype=bool).reshape(3, -1), [[0, 0, 1], [0, t, 0], [0, t, 1]],
            )
        assert native.wire_masks(geom[:4], wire_u, wire_v, jumper[:2], 0.09, 0.04, 0.2) is None


@pytest.mark.parametrize("y,expected", [(0.0, 1), (0.45, 1), (0.450001, 0)])
def test_junction_contact_at_metallic_tolerance_and_reversed_bus(y, expected):
    bars = [(4.0, 0.0, -4.0, 0.0), (-4.0, 12.0, 4.0, 12.0)]
    wires = [(0.0, y, 0.0, 12.0)]
    dots = [(0.0, y, 0.125), (0.0, 12.0, 0.125)]
    zero = np.empty(0, dtype=np.int32)
    edges = dict(
        precomputed_metallic_wire_uv_np=(zero, zero),
        precomputed_bus_wire_edges=[],
        precomputed_junction_wire_uv_np=(np.arange(2, dtype=np.int32), np.zeros(2, dtype=np.int32)),
    )
    for override in (None, np.asarray(dots)):
        assert sld._count_same_voltage_direct_bus_shorts(
            bars, wires, dots, **edges, junction_arr_override=override,
        ) == expected


@pytest.mark.parametrize("jumpers,expected", [(set(), 1), ({0}, 0), ({1}, 0), ({2}, 1)])
def test_split_bus_crossing_isolated_by_jumper_indices(jumpers, expected):
    bars = [(-5.0, 0.0, 5.0, 0.0)]
    wires = [(0.0, 0.0, 0.0, 5.0), (0.0, 0.0, 0.0, -5.0)]
    wires.extend((float(x), 11.0, float(x + 1), 11.0) for x in range(600))
    u = np.array([0, *range(2, 601)], dtype=np.int32)
    v = u + 1
    opts = dict(
        jumper_wire_indices=jumpers, wire_arr_override=np.asarray(wires),
        wire_bboxes_arr_override=np.array([sld._seg_bbox(w) for w in wires]),
    )
    assert sld._count_wire_piercing_busbar_violations(
        wires, bars, [], precomputed_aw_ep_uv_np=(u, v), **opts,
    ) == expected
    assert sld._count_wire_piercing_busbar_violations(
        wires, bars, [], precomputed_aw_ep_edges=(u.tolist(), v.tolist()), **opts,
    ) == expected


def test_bus_tap_masks_cover_rounded_distance_threshold_and_reversed_bars():
    wires = np.array([
        [0, 0.45, 0, 3], [1, 1, 1, 2], [2, 1.000001, 2, 2], [3, 0, 3, 1],
        [9, 0, 10, 0], [-2, -3, -2, 3], [7, 0, 7, 0],
    ], dtype=float)
    bars = np.array([[8, 0, -5, 0], [0, 3, 0, 3], [0, 1, 1, 2]], dtype=float)
    jumper = np.arange(len(wires)) == 3
    expected = []
    for i, bus in enumerate(bars):
        d2 = np.minimum(*(sld._pt_seg_dist2_np(*p, *bus) for p in (wires[:, :2].T, wires[:, 2:].T)))
        for j in np.flatnonzero((np.sqrt(d2) <= 1.0) & ~jumper):
            expected.append((i, j, 1 + 2 * int(d2[j] <= 1) + 4 * int(d2[j] <= 0.45**2)))
    assert expected[:4] == [(0, 0, 7), (0, 1, 3), (0, 4, 3), (0, 6, 7)]
    native = sld._sld_graph
    if native is not None:
        raw = native.bus_taps(wires, bars, jumper, 1.0, 0.45)
        np.testing.assert_array_equal(np.frombuffer(raw, dtype=np.int32).reshape(-1, 3), expected)
        assert native.bus_taps(wires, bars, jumper[:-1], 1.0, 0.45) is None
        assert native.bus_taps(wires, bars, jumper, 0.3, 0.45) is None
