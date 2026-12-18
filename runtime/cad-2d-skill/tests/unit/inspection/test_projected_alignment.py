"""Check first-angle positions in the serialized DXF, independently of source view sizes."""

import ezdxf
import pytest

from cad_skill_core.geometry.dxf_writer import write_dxf
from cad_skill_core.inspection.checks import inspect_drawing
from cad_skill_core.layout import apply_annotations, plan_layout
from cad_skill_core.modeling3d.hlr_projector import build_hlr_multi_view_entities
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D
from cad_skill_core.schema.models import DrawingSpec


@pytest.fixture()
def projected_box(valid_context, tmp_path):
    mesh = build_solid_mesh(Box3D(kind="box", source_id="src", width=120, depth=62, height=40))
    names, entities, groups, dims = build_hlr_multi_view_entities(mesh, source_id="src")
    spec = DrawingSpec.model_validate({
        "schema_version": "1.0",
        "project": {"name": "Readback", "drawing_type": "part", "drawing_number": "TEST-P"},
        "standard": {"family": "GB/T", "units": "mm", "projection": "first-angle"},
        "sheet": {"size": "A3", "orientation": "landscape", "scale": "1:2"},
        "requirements": {"views": names},
        "geometry": {
            "parameters": {"projected_from_3d_file": "box.step", "section_mode": "none"},
            "entities": entities, "view_entity_indices": groups,
        },
        "dimensions": dims,
        "provenance": [{"id": "src", "file": "box.step", "locator": "model", "confidence": 1.0}],
    })
    standard, fonts = valid_context.standard, valid_context.font_result
    raw = write_dxf(spec, standard, fonts, tmp_path / "raw.dxf")
    doc = ezdxf.readfile(raw.path)
    plan = apply_annotations(doc, plan_layout(spec, standard), spec, standard, fonts)
    source = tmp_path / "box.dxf"
    doc.saveas(source)
    assert inspect_drawing(spec, source, plan, standard, fonts).passed

    def check(view_name, dx, dy, *, parameters=None, stretch=False):
        changed = ezdxf.readfile(source)
        view = next(v for v in plan.views if v.name == view_name)
        for handle in view.source_handles:
            item = changed.entitydb[handle]
            if stretch:
                item.scale(1.01, 1, 1)
            else:
                item.translate(dx, dy, 0)
        output = tmp_path / "reopened.dxf"
        changed.saveas(output)
        current = spec.model_copy(deep=True)
        if parameters is not None:
            current.geometry.parameters = parameters
        report = inspect_drawing(current, output, plan, standard, fonts)
        return [issue for issue in report.issues if issue.code == "LAYOUT_PROJECTION_ALIGNMENT"], view.source_handles

    return check


@pytest.mark.parametrize("view,shift,axis", [
    ("left", (0, 39.1045), "Y"), ("top", (-7, 0), "X"), ("front", (0, 0.012), "Y"),
])
def test_readback_finds_equal_sized_but_misaligned_views(projected_box, view, shift, axis):
    findings, handles = projected_box(view, *shift)
    assert len(findings) == 1
    issue, = findings
    assert view in issue.message and axis in issue.message
    assert set(handles).intersection(issue.entity_handles)
    assert issue.severity == "error"


def test_reopened_top_and_side_must_have_the_same_depth(projected_box):
    findings, _ = projected_box("left", 0, 0, stretch=True)
    assert any("depth" in issue.message for issue in findings)


@pytest.mark.parametrize("parameters", [
    {}, {"projected_from_3d_file": "cut.step", "section_mode": "full"},
    {"projected_from_3d_file": "drawing.step", "orthographic_check": False},
])
def test_independent_views_and_sections_do_not_inherit_full_projection_rule(projected_box, parameters):
    assert not projected_box("left", 0, 12, parameters=parameters)[0]


def test_readback_allows_submillimetre_serialization_noise_and_separation(projected_box):
    assert not projected_box("top", 0.0005, -12)[0]
    assert not projected_box("left", 12, -0.0005)[0]
