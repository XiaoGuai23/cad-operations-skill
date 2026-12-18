"""Visible-over-hidden subtraction must match the ordered full scan."""

from math import nextafter

from cad_skill_core.modeling3d import hlr_projector as hlr
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D


def test_small_or_empty_projection_skips_bounds():
    lines = [(0., 0., 1., 1.)] * 100
    assert hlr._visible_overlap_bounds(lines, []) is None
    assert hlr._visible_overlap_bounds([], lines) is None
    assert hlr._visible_overlap_bounds(lines[:4], lines[:4]) is None


def test_filtered_projection_matches_full_scan_at_cut_boundaries(monkeypatch):
    tol = hlr._PROJECTION_RESOLUTION_MM
    beyond = nextafter(tol, 1.)
    visible = [
        (6., tol, 4., tol),       # reversed, exactly at tolerance
        (7., beyond, 8., beyond), # just outside, still needs the exact test
        (1., 0., 2., 0.),
        (10., 0., 11., 0.),       # shared endpoint
        (tol, 4., tol, 6.),       # vertical
        (7., 7., 3., 3.),         # oblique
        (11., 5., 15., 5.),       # covers the complete hidden line
    ]
    hidden = [
        (0., 0., 10., 0.), (0., 10., 0., 0.),
        (0., 0., 10., 10.), (12., 5., 14., 5.),
    ]
    # Disjoint rows make this a large projection without changing the cuts above.
    visible.extend((1., y, 4., y) for y in range(20, 120))
    hidden.extend((2., y, 8., y) for y in range(20, 120))
    assert hlr._visible_overlap_bounds(visible, hidden) is not None
    mesh = build_solid_mesh(Box3D(kind="box", width=20, depth=10, height=130, source_id="b"))

    def project():
        merged = iter((visible, hidden))
        monkeypatch.setattr(hlr, "_coalesce_collinear_2d", lambda _: next(merged))
        return hlr.project_mesh_view_hlr(mesh, "front", source_id="b")

    actual = project()
    monkeypatch.setattr(hlr, "_visible_overlap_bounds", lambda *_: None)
    assert actual == project()
    spans = [(e.start, e.end) for e in actual if e.layer == "HIDDEN"]
    assert spans[:7] == [
        ((0., 0.), (1., 0.)), ((2., 0.), (4., 0.)), ((6., 0.), (10., 0.)),
        ((0., 10.), (0., 6.)), ((0., 4.), (0., 0.)),
        ((0., 0.), (3., 3.)), ((7., 7.), (10., 10.)),
    ]
    assert spans[7:] == [((4., y), (8., y)) for y in range(20, 120)]
