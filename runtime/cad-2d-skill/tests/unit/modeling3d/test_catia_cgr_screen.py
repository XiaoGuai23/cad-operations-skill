"""CGR-only screen checks. Generated geometry, with no external fixtures."""

import json
from types import SimpleNamespace

import numpy as np
import pytest

from cad_skill_core.modeling3d import catia_cgr_screen as screen


def _native(parts):
    points, ix = np.unique(parts.reshape(-1, 3), axis=0, return_inverse=True)
    return dict(display_triangle_count=len(parts)), dict(xyz=points, triangles=ix.reshape(-1, 3))


def _pyramid():
    points = np.array([[0., 0., 0.], [4., 0., 0.], [0., 3., 0.], [1., 1., 2.]])
    return points[[[0, 2, 1], [0, 1, 3], [1, 2, 3], [2, 0, 3]]]


def test_block_samples_and_minima_equal_whole_mesh(tmp_path, monkeypatch):
    parts = np.tile(_pyramid(), (23, 1, 1))
    parts += np.repeat(np.arange(23), 4)[:, None, None] * .125
    monkeypatch.setattr(screen.sampling, "_MAX_TRIANGLES", 40)
    monkeypatch.setattr(screen.sampling, "_MAX_SAMPLES", 31)
    source = screen._stage(np.array_split(parts, 3), tmp_path, "left")
    assert len(source) == 3
    np.testing.assert_array_equal(screen._samples(source), screen.sampling._samples(parts))
    other = parts[::-1] + [.01, 0., 0.]
    target = screen._stage(np.array_split(other, 4), tmp_path, "right")
    result = screen._directed(source, target)
    reference = screen.sampling._directed(parts, other, .04, "test")
    assert result["sample_count"] == reference["sample_count"] == 31
    assert result["max_distance_mm"] == reference["max_distance_mm"]


@pytest.mark.parametrize("budget", ["_MAX_BATCH_PAIRS", "_MAX_DISTANCE_PAIRS"])
def test_budgets_span_all_blocks(tmp_path, monkeypatch, budget):
    face = _pyramid()[:1]
    source = screen._stage([face], tmp_path, "test")
    monkeypatch.setattr(screen.sampling, budget, 5 if budget == "_MAX_DISTANCE_PAIRS" else 3)
    # Each target alone requires four evaluations. A second target block
    # cannot reset the remaining distance budget.
    with pytest.raises(ValueError):
        screen._directed(source, source + source)


@pytest.mark.parametrize("fault", ["translated", "extra_native", "extra_step", "bad_ix",
                                   "nan", "degenerate", "count", "oversized", "interrupted"])
def test_rejects_without_adjustment_and_always_cleans_up(tmp_path, monkeypatch, fault):
    step = native = _pyramid()
    more = np.concatenate([step, step + [10., 0., 0.]])
    if fault == "translated":
        step = step + [.041, 0., 0.]
    if fault == "extra_native":
        native = more
    if fault == "extra_step":
        step = more
    graph, arrays = _native(native)
    if fault == "bad_ix":
        arrays["triangles"][0, 0] = -1
    if fault == "nan":
        arrays["xyz"][0, 0] = np.nan
    if fault == "degenerate":
        arrays["triangles"][0, 1] = arrays["triangles"][0, 0]
    if fault == "count":
        graph["display_triangle_count"] -= 1
    if fault == "oversized":
        monkeypatch.setattr(screen, "_MAX_CGR", 3)

    def step_parts(*_):
        yield step
        if fault == "interrupted":
            raise RuntimeError("mesher failed")

    monkeypatch.setattr(screen, "_step_parts", step_parts)
    with pytest.raises(ValueError):
        screen.screen_cgr_step(tmp_path / "shape.step", graph, arrays, {}, dict(jets={}))
    assert not list(tmp_path.iterdir())


def test_actual_step_screen_has_only_summary_data(tmp_path):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_Writer, STEPControl_AsIs

    path = tmp_path / "shape.step"
    writer = STEPControl_Writer()
    assert writer.Transfer(BRepPrimAPI_MakeBox(2., 3., 4.).Shape(), STEPControl_AsIs) == IFSelect_RetDone
    with path.open("xb") as out:
        assert writer.WriteStream(out) == IFSelect_RetDone
    points = np.array([[x, y, z] for z in (0., 4.) for y in (0., 3.) for x in (0., 2.)])
    squares = [(0, 2, 3, 1), (4, 5, 7, 6), (0, 1, 5, 4), (2, 6, 7, 3), (0, 4, 6, 2), (1, 3, 7, 5)]
    ix = np.array([row for a, b, c, d in squares for row in [[a, b, c], [a, c, d]]])
    graph = dict(display_triangle_count=12, faces=[{}]*6)
    report = screen.screen_cgr_step(path, graph, dict(xyz=points, triangles=ix), {}, dict(jets={}))
    assert report["status"] == "sampled_match" and not report["geometry_equivalence_verified"]
    assert report["max_distance_mm"] < 1e-12 and report["limit_mm"] == .04
    assert report["jet_pole_count"] == 0 and report["analytic_pole_count"] == 0
    assert report["step_triangles"] == report["cgr_triangles"] == 12
    assert report["step_to_cgr"]["sample_count"] == report["cgr_to_step"]["sample_count"] == 20
    serialized = json.dumps(report, allow_nan=False)
    assert "[" not in serialized and str(path.name) not in serialized
    assert list(tmp_path.iterdir()) == [path]


def _spline(rows):
    class Spline:
        def Pole(self, i, j):
            p = rows[i-1][j-1]
            return SimpleNamespace(Coord=lambda: tuple(p[k] for k in "xyz"))

        def IsURational(self):
            return False

        IsVRational = IsUPeriodic = IsVPeriodic = IsURational

        def UDegree(self):
            return 10

        VDegree = UDegree

        def NbUPoles(self):
            return 11

        NbVPoles = NbUPoles

        def NbUKnots(self):
            return 2

        NbVKnots = NbUKnots

        def UKnot(self, i):
            return float(i-1)

        VKnot = UKnot

        def UMultiplicity(self, i):
            return 11

        VMultiplicity = UMultiplicity

    return SimpleNamespace(BSpline=Spline)


def _tip():
    # x=u, y=u*v. The complete u=0 control row is one point.
    rows = [[dict(x=i/10, y=i*j/100, z=0.) for j in range(11)] for i in range(11)]
    return dict(kind="nurbs", poles=dict(kind="polynomial", rows=rows),
                u_knots=[0.]*11 + [1.]*11, v_knots=[0.]*11 + [1.]*11,
                u_periodic=False, v_periodic=False, u_degree=10, v_degree=10)


def test_de_casteljau_bound_covers_the_entire_linear_pole_trim():
    source = _tip()
    surface = _spline(source["poles"]["rows"])
    uv = np.array([[0., 0.], [1e-6, 1.]])
    bound = screen._cap_bound(surface, source, np.zeros(3), uv, uv)
    assert np.sqrt(2)*1e-6 <= bound < 1.415e-6


@pytest.mark.parametrize("fault", ["pole", "knot", "noncollapsed", "trim", "interior"])
def test_coincident_nodes_do_not_prove_a_tip(fault):
    source = _tip()
    rows = _tip()["poles"]["rows"]
    uv = np.array([[0., 0.], [1e-6, 1.]])
    stored = uv.copy()
    if fault == "pole":
        rows[0][1]["x"] += 1e-12
    if fault == "knot":
        source["v_knots"][-2] -= 1e-12
    if fault == "noncollapsed":
        rows[0][1]["x"] = source["poles"]["rows"][0][1]["x"] = 1e-5
    if fault == "trim":
        stored[0, 0] = 1e-8
    if fault == "interior":
        rows[5][6]["y"] += .1
    with pytest.raises(ValueError):
        screen._cap_bound(_spline(rows), source, np.zeros(3), uv, stored)
