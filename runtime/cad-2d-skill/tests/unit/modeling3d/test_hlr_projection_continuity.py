"""Regression cases for source-supported projection edges and real openings."""

from cad_skill_core.geometry.entities import LineEntity
from cad_skill_core.modeling3d.exporters import combine_solid_meshes, transform_solid_mesh
from cad_skill_core.modeling3d.hlr_projector import _coalesce_collinear_2d, project_mesh_view_hlr
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D, Cylinder3D


def test_projected_cylinder_rim_reaches_both_silhouette_extrema():
    # The first projected chord is only 0.0602 mm wide, but it closes the end face.
    body = Cylinder3D(kind="cylinder", outer_diameter=25., height=13., source_id="cylinder")
    mesh = build_solid_mesh(body, circle_segments=64)
    edges = project_mesh_view_hlr(mesh, "front", source_id="cylinder")
    assert {(e.start, e.end) for e in edges if isinstance(e, LineEntity) and e.layer == "OUTLINE"} == {
        ((0., 0.), (25., 0.)), ((0., 13.), (25., 13.)),
        ((0., 0.), (0., 13.)), ((25., 0.), (25., 13.)),
    }


def test_hidden_rib_span_shares_its_visible_endpoints_without_overshoot():
    def block(width, depth, height):
        return build_solid_mesh(Box3D(kind="box", width=width, depth=depth, height=height, source_id="b"))
    mesh = combine_solid_meshes([
        block(100, 10, 20),
        transform_solid_mesh(block(6, 20, 35), translate=(0., -16., 0.)),
    ])
    edges = project_mesh_view_hlr(mesh, "front", source_id="rib")
    spans = sorted((e.start[0], e.end[0], e.layer) for e in edges
                   if isinstance(e, LineEntity) and e.start[1] == e.end[1] == 20.)
    assert spans == [(0., 47., "OUTLINE"), (47., 53., "HIDDEN"), (53., 100., "OUTLINE")]


def test_positive_gap_short_chamfer_and_near_parallel_chords_remain_distinct():
    edges = [
        (0., 0., 4., 0.), (4.01, 0., 8., 0.),
        (8., 0., 8.05, 0.05), (8.05, 0.05, 9., 0.05),
        (0., 1., 1., 1.), (1., 1., 6., 1.01),
    ]
    merged = _coalesce_collinear_2d(edges)
    assert len(merged) == len(edges)
    assert {tuple(round(c, 5) for c in edge) for edge in merged} == set(edges)
