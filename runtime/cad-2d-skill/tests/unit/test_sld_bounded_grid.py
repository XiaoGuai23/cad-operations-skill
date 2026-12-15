"""Large model coordinates must not turn a spatial lookup into an area-sized allocation."""

from __future__ import annotations

from random import Random

import pytest

from cad_skill_core.electrical import sld


@pytest.mark.parametrize("budget", ["_MAX_GRID_SPAN", "_MAX_GRID_ENTRIES"])
def test_compressed_grid_keeps_candidates_padding_and_strip_order(monkeypatch, budget):
    rng = Random(1905)
    boxes = []
    for _ in range(58):
        x, y = rng.randrange(-65, 65), rng.randrange(-80, 80)
        boxes.append((x, y, x + rng.randrange(0, 22), y + rng.randrange(0, 42)))
    boxes += [(-1, -1, 0, 0), (-1, -1, 0, 0), (0.5, 0, 2, 3)]
    kw = dict(cell_size=3.0, pad=0.5)
    queries = [*boxes, (-1, -1, -1, -1), (0, 0, 0, 0), (75, 91, 89, 110)]
    grid = sld._build_bbox_grid(boxes, **kw)
    expected = [sld._query_bbox_grid(grid, b, **kw) for b in queries]
    pairs = sld._candidate_pairs_from_bboxes(boxes, tol=0.5)
    cell_pairs = sld._candidate_pairs_from_grid(boxes, grid, tol=0.5)
    monkeypatch.setattr(sld, budget, 3)
    compressed = sld._build_bbox_grid(boxes, **kw)
    assert compressed.overflow
    assert [sld._query_bbox_grid(compressed, b, **kw) for b in queries] == expected
    assert sld._candidate_pairs_from_bboxes(boxes, tol=0.5) == pairs
    assert sld._candidate_pairs_from_grid(boxes, compressed, tol=0.5) == cell_pairs


def test_extreme_cells_and_giant_queries_match_their_actual_ranges():
    huge = 10**10
    boxes = [
        (0, 0, 1, 1), (-huge, -huge, huge, huge), (4, -1, 5, 0),
        (0, 2**31, 0, 2**31), (-huge, -huge, huge, 0),
    ]
    grid = sld._build_bbox_grid(boxes, cell_size=1.0)
    assert len(grid) == 8
    assert len(grid.spans) == len(boxes)
    for query, expected in [
        ((0, 0, 0, 0), [0, 1, 4]), ((0, 2**31, 0, 2**31), [1, 3]),
        ((-huge, -huge, huge, huge), [0, 1, 2, 3, 4]), ((huge + 2, 0, huge + 3, huge), []),
    ]:
        assert sorted(sld._query_bbox_grid(grid, query, cell_size=1.0)) == expected
    check_dot = sld._build_junction_dot_checker([(0.0, 0.0, float(huge))])
    assert check_dot(huge, 0)
    assert not check_dot(huge, huge)


def test_large_diagonal_wire_and_device_preserve_graph_contacts(monkeypatch):
    buses = [(0.0, float(i * 10), 80.0, float(i * 10)) for i in range(17)]
    build = sld._build_bbox_grid
    allocations = []

    def measure(boxes, **kw):
        grid = build(boxes, **kw)
        allocations.append(len(grid))
        return grid

    monkeypatch.setattr(sld, "_build_bbox_grid", measure)
    monkeypatch.setattr(sld, "_np", None)
    for length in (1600.0, 100_000_000.0):
        end_dot = ("circle", (length, length + 1, 1.0))
        diag = ("seg", (length, length, 2 * length, 2 * length))
        report = sld._audit_equipment_wire_bus_graph(
            [], [(0.0, 0.0, length, length)], buses,
            equip_prims_override=[[end_dot], [diag]],
        )
        assert report["detached_equip_entity_count"] == 0
    assert allocations and max(allocations) <= sld._MAX_GRID_SPAN
