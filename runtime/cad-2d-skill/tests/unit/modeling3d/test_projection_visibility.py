"""Projected linework is canonicalized per view before dimension handles are assigned."""
import pytest

from cad_skill_core.geometry.entities import CircularEntity, LineEntity, PolylineEntity
from cad_skill_core.modeling3d import hlr_projector as hlr
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D


def _line(a, b, layer="OUTLINE", source="s"):
    return LineEntity(kind="line", start=a, end=b, source_id=source, layer=layer)


def _poly(points, layer="HIDDEN"):
    return PolylineEntity(kind="polyline", vertices=points, source_id="s", layer=layer)


def _arc(start, sweep, layer="OUTLINE", radius=5.):
    return CircularEntity(kind="circular", center=(2., 4.), radius=radius, start_angle=start,
                          sweep=sweep, layer=layer, source_id="s")


def _project_views(monkeypatch, input_edges):
    mesh = build_solid_mesh(Box3D(kind="box", width=10., depth=10., height=10., source_id="s"))
    monkeypatch.setattr(hlr, "project_mesh_view_hlr", lambda *args, **kwargs: list(input_edges))
    _, items, indices, _ = hlr.build_hlr_multi_view_entities(
        mesh, source_id="s", step_hints=hlr._StepEdgeHints(solid_bounds_mm=mesh.actual_bbox_mm()),
        is_assembly=True,
    )
    by_view = [[items[i] for i in ids] for ids in indices.values()]
    assert by_view[0] == by_view[1] == by_view[2]
    assert [i for ids in indices.values() for i in ids] == list(range(len(items)))
    return by_view[0]


def test_precedence_after_projection_splits_reversed_hidden_line_and_preserves_a_small_opening(monkeypatch):
    edges = [
        _line((10., 0.), (0., 0.), "HIDDEN"), _line((2., 0.), (5., 0.)),
        _line((5.00005, 0.), (8., 0.)), _line((4., 0.), (3., 0.)),
        _line((4., 0.), (6., 0.), "HIDDEN"),
    ]
    result = _project_views(monkeypatch, edges)
    assert [(e.start[0], e.end[0]) for e in result if e.layer == "HIDDEN"] == [
        (10., 8.), (5.00005, 5.), (2., 0.),
    ]
    assert [e for e in result if e.layer == "OUTLINE"] == edges[1:3]


def test_touching_endpoints_parallel_features_and_independent_sources_are_retained(monkeypatch):
    edges = [
        _line((0., 0.), (7., 0.)), _line((7., 0.), (9., 0.)),
        _line((0., .00001), (7., .00001), "HIDDEN"), _line((1., 0.), (5., .0001)),
        _line((0., 0.), (7., 0.), "HIDDEN", source="other"), _line((3., -2.), (3., 2.)),
        _arc(90., 30.), _arc(120., 60., "HIDDEN"), _arc(90., 30., "HIDDEN", 5.00001),
    ]
    assert _project_views(monkeypatch, edges) == edges


def test_reversed_polyline_duplicate_and_visible_interval_on_diagonal(monkeypatch):
    points = [(0., 0.), (2., 2.), (6., 6.), (8., 6.)]
    result = _project_views(monkeypatch, [
        _poly(points), _poly(list(reversed(points))), _line((3., 3.), (5., 5.)),
    ])
    hidden = [e.vertices if e.kind == "polyline" else [e.start, e.end] for e in result if e.layer == "HIDDEN"]
    assert hidden == [[(0., 0.), (2., 2.), (3., 3.)], [(5., 5.), (6., 6.), (8., 6.)]]


def test_arc_with_normalized_start_and_exact_circle_shadow(monkeypatch):
    edges = [_arc(-90., 180.), _arc(270., 180., "HIDDEN"), _arc(70., 360., radius=7.),
             _arc(0., 360., "HIDDEN", 7.)]
    assert _project_views(monkeypatch, edges) == [edges[0], edges[2]]


def test_unrelated_nearly_collinear_lines_do_not_hide_a_real_end(monkeypatch):
    edges = [_line((1., 0.), (0., -1.)), _line((2., 1.), (.5, -.5), "HIDDEN")]
    visible, hidden = _project_views(monkeypatch, edges)
    assert visible == edges[0]
    assert hidden.start == (2., 1.) and hidden.end == pytest.approx((1., 0.))


def test_fine_chords_require_a_native_arc_and_full_coverage():
    from math import cos, radians, sin

    from cad_skill_core.modeling3d.projected_extrema import _native_arc_coverage

    def samples(start, end, layer, count=256):
        points = [(2. + 5. * cos(radians(start + i * (end - start) / count)),
                   4. + 5. * sin(radians(start + i * (end - start) / count))) for i in range(count + 1)]
        return _poly(points, layer)

    circle = _arc(0., 360., "HIDDEN")
    front = samples(0., 180., "OUTLINE")
    back = samples(360., 180., "OUTLINE")
    assert _native_arc_coverage([circle, front, back]) == [front, back]
    # A real angular gap, a coarse polygon and a path outside the arc are not equivalents.
    for item in (samples(180., 359.99, "OUTLINE"), samples(180., 360., "OUTLINE", 4)):
        assert _native_arc_coverage([circle, front, item]) == [circle, front, item]
    rim = _arc(330., 60.)
    same = samples(350., 370., "HIDDEN")
    extension = samples(355., 402., "HIDDEN")
    assert _native_arc_coverage([rim, same, extension]) == [rim, extension]
    assert _native_arc_coverage([front, back]) == [front, back]


def test_subdivision_noise_on_a_hidden_copy_does_not_fragment_the_visible_path(monkeypatch):
    points = [(0., 0.), (1., .1), (2., .2), (3., .3)]
    visible = _poly(points, "OUTLINE")
    nearly = _poly([(3., .3), (2.00001, .20000101), (1., .1), (0., 0.)])
    other = _poly([(x, y + .00001) for x, y in points])
    assert _project_views(monkeypatch, [nearly, visible, other]) == [visible, other]
    assert _project_views(monkeypatch, [nearly, visible]) == [visible]
