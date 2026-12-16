"""Projection callouts need corroborating solid geometry, not just a set of circles."""

from dataclasses import replace
import json
from pathlib import Path

import ezdxf
import numpy as np
import pytest

from cad_skill_core.geometry.entities import CircularEntity, LineEntity
from cad_skill_core.inspection.unified_acceptance import _cross_check_geometry_associations
from cad_skill_core.modeling3d.assembly_mates import _build_blind_hole_housing_mesh
from cad_skill_core.modeling3d.exporters import combine_solid_meshes, export_step, transform_solid_mesh
from cad_skill_core.modeling3d.hlr_projector import (
    build_hlr_multi_view_entities,
    load_3d_mesh_from_file,
    project_external_3d_file_to_2d,
    project_mesh_view_hlr,
)
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D, CompoundSolid3D, Flange3D, Loft3D, LoftSection3D
from cad_skill_core.modeling3d.projected_dimensions import build_projected_diameters
from cad_skill_core.revision.post_verify import resolve_document_dimlfac, resolve_effective_dimlfac


def _flange():
    return build_solid_mesh(Flange3D(
        kind="flange_3d", source_id="part", outer_diameter=120, bore_diameter=32, thickness=12,
        hub_diameter=48, hub_height=8, hole_count=6, hole_diameter=10, bolt_circle_diameter=90,
    ))


def _callouts(mesh, view="top"):
    entities = project_mesh_view_hlr(mesh, view, source_id="part")
    # Projection order cannot decide which circle is the outer diameter.
    entities.reverse()
    before = [entity.model_dump() for entity in entities]
    views = {view: list(range(len(entities)))}
    dims, report = build_projected_diameters(mesh, entities, views, "part")
    assert views[view] == list(range(len(entities)))
    assert [e.model_dump() for e in entities[:len(before)]] == before
    assert len(entities) == len(before) + int(report["hole_pattern"] is not None)
    for dim in dims:
        target = entities[dim["target_entity_index"]]
        assert isinstance(target, CircularEntity) and dim["owner_view"] == view
        assert dim["value"] == pytest.approx(2 * target.radius)
        assert dim["origin"] == "derived"
        assert "suffix" not in dim and "tolerance_upper" not in dim
    return {d["param_key"]: d for d in dims}, report, entities


@pytest.mark.parametrize("view", ["top", "front", "left"])
def test_verified_ring_and_bore_are_independent_of_view_and_origin(view):
    mesh = _flange()
    vertices = mesh.vertices.copy()
    if view == "front":
        vertices[:, 1:3] = np.column_stack((-mesh.vertices[:, 2], mesh.vertices[:, 1]))
    elif view == "left":
        vertices = -mesh.vertices[:, [2, 0, 1]]
        vertices[:, 2] *= -1
    dims, report, entities = _callouts(replace(mesh, vertices=vertices + [123.5, -1200, 80]), view)
    assert {k: d["value"] for k, d in dims.items()} == {
        "outer_diameter": 120, "bore_diameter": 32, "bolt_hole_diameter": 10, "bolt_circle_diameter": 90,
    }
    assert dims["bolt_hole_diameter"]["prefix"] == "6×⌀"
    ring = report["hole_pattern"]
    assert ring["count"] == len(set(ring["member_indices"])) == 6
    assert entities[ring["pitch_circle_index"]].layer == "CENTER"
    assert report["source"] == "projected_mesh" and report["limitations"]


def test_blind_bolt_holes_do_not_hide_the_real_central_bore():
    mesh = _build_blind_hole_housing_mesh(
        outer_diameter=120, bore_diameter=32, housing_h=12, bolt_circle_diameter=90,
        hole_count=6, hole_diameter=10, blind_hole_depth=8,
    )
    dims, report, entities = _callouts(mesh)
    assert sum(isinstance(e, CircularEntity) and e.radius == 5 for e in entities) == 6
    assert set(dims) == {"outer_diameter", "bore_diameter"}
    assert report["hole_pattern"] is None


def test_mixed_circle_ring_cannot_be_reported_as_a_smaller_regular_pattern():
    locations = [(35 * np.cos(a), 35 * np.sin(a)) for a in np.arange(6) * np.pi / 3]
    mesh = build_solid_mesh(CompoundSolid3D(
        kind="compound_3d", base_shape="cylinder", source_id="part",
        through_holes=[(x, y, 10) for x, y in locations[::2]],
        bosses=[dict(kind="cylinder_boss", x=x, y=y, diameter=10, height=7) for x, y in locations[1::2]],
    ))
    dims, report, _ = _callouts(mesh)
    assert set(dims) == {"outer_diameter"}
    assert report["hole_pattern"] is None


@pytest.mark.parametrize("feature", ["bosses", "rectangular_holes", "counterbores"])
def test_repeated_circles_do_not_imply_a_pitch_circle(feature):
    corners = [(x, y) for x in (-30, 30) for y in (-20, 20)]
    square = [(x, y) for x in (-25, 25) for y in (-25, 25)]
    args = {
        "bosses": {"bosses": [dict(kind="cylinder_boss", x=x, y=y, diameter=10, height=8)
                               for x, y in square]},
        "counterbores": {"counterbores": [dict(x=x, y=y, through_diameter=6, cbore_diameter=10, cbore_depth=3)
                                           for x, y in square]},
        "rectangular_holes": {"through_holes": [(x, y, 10) for x, y in corners]},
    }[feature]
    mesh = build_solid_mesh(CompoundSolid3D(kind="compound_3d", base_shape="cylinder", source_id="part", **args))
    dims, report, _ = _callouts(mesh)
    assert set(dims) == {"outer_diameter"}
    assert report["hole_pattern"] is None


def test_open_mesh_and_tapered_walls_are_not_cylindrical_holes():
    flange = _flange()
    dims, report, _ = _callouts(replace(flange, faces=flange.faces[1:]))
    assert not dims and report["status"] == "unverified_mesh_topology"
    taper = build_solid_mesh(Loft3D(
        kind="loft_3d", source_id="part", wall_thickness=4, slices_per_span=2,
        sections=[LoftSection3D(z=0, shape="circle", diameter=90),
                  LoftSection3D(z=38, shape="circle", diameter=86)],
    ))
    assert not _callouts(taper)[0]
    _, _, front = _callouts(taper, "front")
    assert any(isinstance(e, LineEntity) and {e.start, e.end} == {(0, 0), (2, 38)} for e in front)


def test_stacked_parts_do_not_produce_a_combined_single_part_callout():
    flange = _flange()
    assembly = combine_solid_meshes([flange, transform_solid_mesh(flange, translate=(0, 0, 30))])
    dims, report, _ = _callouts(assembly)
    assert not dims and report["status"] == "unverified_single_shell"


@pytest.mark.parametrize("mode", ["none", "half", "full"])
def test_square_array_on_rectangular_plate_has_no_invented_pitch_circle(mode):
    plate = build_solid_mesh(CompoundSolid3D(
        kind="compound_3d", base_shape="box", source_id="part", width=110, depth=80, base_height=12,
        through_holes=[(x, y, 10) for x in (-25, 25) for y in (-25, 25)],
    ))
    report = {}
    _, entities, views, dims = build_hlr_multi_view_entities(
        plate, source_id="part", section_mode=mode, dimension_report=report,
    )
    assert report["hole_pattern"] is None and report["outer_diameter_mm"] is None
    assert not any(isinstance(e, CircularEntity) and e.layer == "CENTER" for e in entities)
    assert len([i for i in views["top"] if isinstance(entities[i], CircularEntity)]) == 4
    assert sorted(d["value"] for d in dims if d["kind"] == "linear") == [12, 80, 110]
    assert not any(d.get("param_key") or "×" in d.get("prefix", "") for d in dims)


@pytest.mark.parametrize("mode", ["none", "half"])
def test_step_sheet_has_editable_dimensions_and_one_pitch_circle(tmp_path, mode):
    step = export_step(_flange(), tmp_path / "flange.step")
    result = project_external_3d_file_to_2d(step, tmp_path / "sheet", section_mode=mode)
    assert result["status"] == "passed", result
    evidence = result["dimension_metadata"]
    assert evidence["owner_view"] == "top" and evidence["hole_pattern"]["count"] == 6
    assert evidence["dimension_count"] == 5
    assert (result["hatch_count"] > 0) == (mode == "half")
    audit = json.loads(Path(result["audit_path"]).read_text(encoding="utf-8"))
    assert audit["summary"]["errors"] == 0
    doc = ezdxf.readfile(result["dxf_path"])
    assert not doc.audit().has_errors
    msp = doc.modelspace()
    dimensions = list(msp.query("DIMENSION"))
    assert len(dimensions) == 5
    assert [d.dxf.text for d in dimensions if d.dimtype in (0, 1)] == ["<>"]
    assert {_plotted_number(d): d.get_measurement() for d in dimensions} == pytest.approx(
        {"20": 20, "⌀120": 120, "⌀32": 32, "6×⌀10": 10, "⌀90": 90}
    )
    assert sum(c.dxf.layer == "CENTER" and abs(c.dxf.radius - 45) < 1e-5 for c in msp.query("CIRCLE")) == 1


def _plotted_number(dim):
    [value] = [t.plain_text() for t in dim.virtual_entities() if t.dxftype() in {"TEXT", "MTEXT"}]
    return value


@pytest.mark.parametrize(("scale", "factor"), [("1:2", 2.0), ("2:1", 0.5)])
def test_projected_linear_dimensions_keep_engineering_size_after_scaling(tmp_path, scale, factor):
    mesh = build_solid_mesh(Box3D(kind="box", source_id="block", width=42.5, depth=30, height=17))
    step = export_step(mesh, tmp_path / "block.step")
    result = project_external_3d_file_to_2d(step, tmp_path / "sheet", scale=scale)
    assert result["status"] == "passed" and result["scale"] == scale
    doc = ezdxf.readfile(result["dxf_path"])
    dimensions = list(doc.modelspace().query("DIMENSION"))
    assert len(dimensions) == 3 and resolve_document_dimlfac(doc) == pytest.approx(factor)
    assert sorted(float(_plotted_number(d)) for d in dimensions) == pytest.approx([17, 30, 42.5])
    for d in dimensions:
        assert d.dxf.text == "<>"
        assert resolve_effective_dimlfac(doc, d) == pytest.approx(factor)
        assert d.get_measurement() * factor == pytest.approx(float(_plotted_number(d)))
    assert not _cross_check_geometry_associations(doc, verify_mm_display=True)
    dimensions[0].dxf.text = "123.45"
    errors = _cross_check_geometry_associations(doc, verify_mm_display=True)
    assert any(e["code"] == "DIMENSION_TEXT_GEOMETRY_MISMATCH"
               and e["handle"] == dimensions[0].dxf.handle for e in errors)


def test_analytic_step_with_trimmed_cylindrical_faces(tmp_path):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    body = BRepPrimAPI_MakeCylinder(60, 12).Shape()
    cuts = [(0, 0, 16)] + [(45 * np.cos(a), 45 * np.sin(a), 5) for a in np.arange(6) * np.pi / 3]
    for x, y, r in cuts:
        axis = gp_Ax2(gp_Pnt(x, y, -1), gp_Dir(0, 0, 1))
        body = BRepAlgoAPI_Cut(body, BRepPrimAPI_MakeCylinder(axis, r, 14).Shape()).Shape()
    step = tmp_path / "analytic.step"
    writer = STEPControl_Writer()
    writer.Transfer(body, STEPControl_AsIs)
    writer.Write(str(step))
    dims, report, _ = _callouts(load_3d_mesh_from_file(step))
    assert report["hole_pattern"]["count"] == 6
    assert dims["bolt_circle_diameter"]["value"] == pytest.approx(90)
    assert dims["bore_diameter"]["value"] == pytest.approx(32)


@pytest.mark.parametrize("requested,expected", [("auto", "5:1"), ("2:1", "2:1"), ("10:1", "5:1")])
def test_small_part_uses_room_for_labels_and_reports_actual_drawing_scale(tmp_path, requested, expected):
    # The front label used to overlap a vertical dimension at 1:1. At 10:1
    # the A3 sheet needs a smaller final scale than the initial request.
    mesh = build_solid_mesh(Box3D(kind="box", source_id="body", width=8, depth=19.4, height=10))
    step = export_step(mesh, tmp_path / "case.step")
    result = project_external_3d_file_to_2d(step, tmp_path / "sheet", scale=requested, sheet_size="A3")
    assert result["status"] == "passed" and result["scale"] == expected
    doc = ezdxf.readfile(result["dxf_path"])
    assert any(f"比例 {expected}" in x.dxf.text for x in doc.modelspace().query("TEXT"))
    dims = list(doc.modelspace().query("DIMENSION"))
    assert sorted(float(_plotted_number(d)) for d in dims) == pytest.approx([8, 10, 19.4])
    assert all(resolve_effective_dimlfac(doc, d) == pytest.approx(1 / float(expected.split(":")[0]))
               for d in dims)
    assert not _cross_check_geometry_associations(doc, verify_mm_display=True)
