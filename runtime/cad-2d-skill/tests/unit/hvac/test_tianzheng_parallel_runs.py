"""Compare separated parallel walls with full healing and half-edge tracing."""

from unittest.mock import patch

import pytest

from cad_skill_core.hvac import tianzheng_graph as graph


def _wall(start, end, offset=0.0, half=100.0):
    return {"x1": start, "x2": end, "y1": offset, "y2": offset, "half_thickness_mm": half}


def _check(plan, *, isolated, **options):
    with patch.object(graph, "_planarize_axis_grid", return_value=None):
        expected = graph.build_tianzheng_bim_graph(plan, **options)
    with patch.object(graph, "_heal_wall_centerlines", wraps=graph._heal_wall_centerlines) as heal:
        actual = graph.build_tianzheng_bim_graph(plan, **options)
        assert heal.called is not isolated
    assert actual == expected
    return actual


@pytest.mark.parametrize("vertical", [False, True])
def test_disjoint_runs_preserve_input_order_and_respond_to_edits(vertical):
    walls = [_wall(526, 1526), _wall(-1000, 0), _wall(0, 1500, -121)]
    if vertical:
        for w in walls:
            w["x1"], w["y1"], w["x2"], w["y2"] = w["y1"], w["x1"], w["y2"], w["x2"]
    plan = {"walls": walls}
    before = _check(plan, isolated=True)
    walls[0]["y1" if vertical else "x1"] = 525
    after = _check(plan, isolated=False)
    assert before["walls"] != after["walls"]


@pytest.mark.parametrize(
    "gap, offset, half, opening, isolated",
    [
        (540, 0, 200, False, False),  # Exact 1.35 times full wall thickness.
        (541, 0, 200, False, True),
        (500, 120, 100, False, False),  # Maximum transverse offset for alignment.
        (500, 121, 100, False, True),
        (1000, 0, 100, True, False),  # Door evidence extends the permissible gap.
        (-15, 0, 100, False, False),  # Overlap at the cap.
    ],
)
def test_gap_and_thickness_boundaries(gap, offset, half, opening, isolated):
    plan = {"walls": [_wall(-1500, 0, half=half), _wall(gap, gap + 1500, offset, half)]}
    if opening:
        plan["openings"] = [{"x": 500.0, "y": 0.0, "width_mm": 1000.0}]
    _check(plan, isolated=isolated)
