"""P&ID snapping with nearly collinear transformed and split curves."""

from __future__ import annotations

import math
import random

import ezdxf
import pytest

from cad_skill_core.process import netlist as pn


def _brute_clusters(points, tol):
    parent = list(range(len(points)))

    def root(i):
        while parent[i] != i:
            i = parent[i]
        return i

    for i, (xi, yi) in enumerate(points):
        for j, (xj, yj) in enumerate(points[:i]):
            dx, dy = xi - xj, yi - yj
            if dx * dx + dy * dy <= tol * tol:
                parent[root(j)] = root(i)
    groups = {}
    for i in range(len(points)):
        groups.setdefault(root(i), []).append(i)
    return groups


def _row_groups(points, tol):
    return pn._separated_row_clusters(
        [(x, y, "cond", i // 2, i % 2) for i, (x, y) in enumerate(points)], tol
    )


def test_reordered_split_rows_keep_euclidean_threshold_and_latest_root():
    rng = random.Random(117)
    points = [(x, y) for y in (-48.0, 0.0, 96.0) for x in range(-4, 20, 2)]
    points.extend((x + 0.75, math.nextafter(y, math.inf)) for x, y in points[:])
    points.extend([(33.0, 26.0), (33.6, 26.7), (34.2, 27.4)])
    for _ in range(10):
        rng.shuffle(points)
        assert _row_groups(points, 1.0) == _brute_clusters(points, 1.0)


def test_false_snap_at_diagonal_threshold_defers_to_grid():
    # The first and third are in range, but their X-neighbour isn't.
    points = [(0.0, 0.0), (0.8, 0.8), (0.95, 0.0)]
    assert _row_groups(points, 1.0) is None


@pytest.mark.parametrize("tol", [0.01, 1.0, 2.0])
def test_band_optimization_matches_exhaustive_or_defers(tol):
    rng = random.Random(8723)
    for _ in range(50):
        points = [(rng.uniform(-5, 5), rng.choice([-2, 0, 10]) + rng.random() * tol)
                  for _ in range(35)]
        groups = _row_groups(points, tol)
        if groups is not None:
            assert groups == _brute_clusters(points, tol)


def test_split_rows_keep_complete_graph_and_issues(monkeypatch):
    doc = ezdxf.new("R2010")
    doc.layers.add("PIPE")
    space = doc.modelspace()
    for y in (-128.0, 10.0, 15.0, 4096.0):
        for x in range(-70, 50, 20):
            space.add_line((x, y), (x + 19, math.nextafter(y, math.inf)),
                           dxfattribs={"layer": "PIPE"})
    actual = pn.extract_pid_netlist(doc)
    monkeypatch.setattr(pn, "_separated_row_clusters", lambda *args: None)
    monkeypatch.setattr(pn, "_sparse_pipe_splits", lambda *args: None)
    expected = pn.extract_pid_netlist(doc)
    assert actual == expected
    assert pn.verify_pid_netlist(actual) == pn.verify_pid_netlist(expected)


@pytest.mark.parametrize(("name", "explicit"), [("PUMP", False), ("TANK", True)])
def test_translated_candidate_ports_and_explicit_ports(tmp_path, name, explicit):
    doc = ezdxf.new("R2010")
    block = doc.blocks.new(name)
    block.add_line((-3, -2), (3, 2))
    if explicit:
        doc.layers.add("PORT")
        block.add_point((1, 0), dxfattribs={"layer": "PORT"})
    ins = doc.modelspace().add_blockref(
        name, (100, 25), dxfattribs={"rotation": 90, "xscale": -2, "yscale": 3},
    )
    path = tmp_path / "rotated.dxf"
    doc.saveas(path)
    first = pn.extract_pid_netlist(doc)
    assert first == pn.extract_pid_netlist(path)
    points = [p["xy"] for p in first["components"][0]["ports"]]
    assert points == ([[100, 23]] if explicit else [[94, 25], [106, 25], [100, 19], [100, 31]])
    ins.dxf.insert = (103, 25)
    moved = pn.extract_pid_netlist(doc)
    assert [p["xy"] for p in moved["components"][0]["ports"]] == [[x + 3, y] for x, y in points]


@pytest.mark.parametrize(("tag", "kind", "subkind", "attrs", "rank"), [
    ("P-1-FEED", "equipment", "pump", {"ROLE": "sink"}, -3.0),
    ("PRODUCT-2", "equipment", "reactor", {"DIR": "IN"}, 3.0),
    ("T-1-STORAGE", "equipment", "tank", {}, -1.5),
    ("进料-产品", "equipment", "tank", {}, 1.5),
    ("放空", "equipment", "vessel", {}, -1.5),
    ("TK-10", "equipment", "tank", {}, 0.0),
    ("来自1", "off_page_connector", "", {}, 3.0),
    ("去往1", "off_page_connector", "", {}, -3.0),
    ("VENT", "valve", "", {}, None),
])
def test_hydraulic_classification_precedence(tag, kind, subkind, attrs, rank):
    comp = {"tag": tag, "kind": kind, "subkind": subkind, "attribs": attrs}
    assert pn._equipment_hydraulic_rank(comp) == rank
