"""Projection must preserve actual creases without exposing triangulation seams."""

import pytest

from cad_skill_core.geometry.entities import HatchEntity, LineEntity
from cad_skill_core.modeling3d.hlr_projector import project_mesh_view_hlr, slice_mesh_section_front
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import Flange3D, Loft3D, LoftSection3D


def _front(body, mode):
    mesh = build_solid_mesh(body)
    if mode == "none":
        return project_mesh_view_hlr(mesh, "front", source_id="part")
    return slice_mesh_section_front(mesh, source_id="part", half_section=mode == "half")


@pytest.mark.parametrize("mode, hatch_count", [("half", 2), ("full", 4), ("none", 0)])
def test_flange_cut_on_mesh_vertices_keeps_bore_and_bolt_hole_walls(mode, hatch_count):
    body = Flange3D(
        kind="flange_3d", source_id="part", outer_diameter=140, bore_diameter=46,
        thickness=18, hub_diameter=72, hub_height=20, bolt_circle_diameter=104,
        hole_diameter=12, hole_count=4,
    )
    entities = _front(body, mode)
    lines = [e for e in entities if isinstance(e, LineEntity)]
    assert sum(isinstance(e, HatchEntity) for e in entities) == hatch_count
    # Every wall on this part is vertical. A diagonal across a cut facet is a false outline.
    assert not [e for e in lines if all(abs(a - b) > 0.001 for a, b in zip(e.start, e.end))]
    centers = [e for e in lines if e.layer == "CENTER"]
    assert len(centers) == int(mode == "half")
    if mode == "half":
        assert centers[0].start == (70, 0) and centers[0].end == (70, 38)
    for x, height in [(47, 38), (93, 38), (116, 18), (128, 18)]:
        layer = "HIDDEN" if mode == "none" or (mode == "half" and x < 70) else "OUTLINE"
        assert any(e.layer == layer and abs(e.start[0] - x) < 0.001
                   and abs(abs(e.end[1] - e.start[1]) - height) < 0.001 for e in lines)


@pytest.mark.parametrize("mode", ["half", "full", "none"])
def test_tapered_wall_keeps_real_shallow_slope(mode):
    body = Loft3D(
        kind="loft_3d", source_id="part", wall_thickness=4, slices_per_span=2,
        sections=[LoftSection3D(z=0, shape="circle", diameter=90),
                  LoftSection3D(z=38, shape="circle", diameter=86)],
    )
    outlines = [e for e in _front(body, mode) if isinstance(e, LineEntity) and e.layer == "OUTLINE"]
    assert any({e.start, e.end} == {(0, 0), (2, 38)} for e in outlines)
    assert any({e.start, e.end} == {(90, 0), (88, 38)} for e in outlines)
    # The projected centre of this hollow taper has no inclined edges.
    assert not [e for e in outlines if abs(e.start[0] - 45) < 0.001 and abs(e.end[1] - e.start[1]) > 1]
