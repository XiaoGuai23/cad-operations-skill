"""Industrial STEP projection cannot silently change units or discard surfaces."""

import re
import sys

import pytest

from cad_skill_core.modeling3d.exporters import export_step, read_assembly_step_parts
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.hlr_projector import load_3d_mesh_from_file
from cad_skill_core.modeling3d.models import Box3D
from cad_skill_core.modeling3d.step_integrity import (
    StepIntegrityError, analytic_fallback_scale_mm, validate_step_shape, validate_step_source,
)


@pytest.fixture
def faceted(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "OCP", None)
    mesh = build_solid_mesh(Box3D(kind="box", width=20., depth=12., height=6., source_id="box"))
    return export_step(mesh, tmp_path / "box.step")


def test_centimetres_use_the_assigned_context_not_comments_or_unused_units(faceted):
    text = faceted.read_text().replace(".MILLI.", ".CENTI.")
    text = text.replace("DATA;", "DATA;\n/* OPEN_SHELL('',()); */\n#900=(LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.));")
    faceted.write_text(text)
    validate_step_source(faceted)
    assert analytic_fallback_scale_mm(faceted) == 10
    triangles, _ = next(iter(read_assembly_step_parts(faceted).values()))
    assert triangles[:, :, 0].max() - triangles[:, :, 0].min() == pytest.approx(200)


@pytest.mark.parametrize("bad_unit", [
    "SI_UNIT(.UNKNOWN.,.METRE.)", "CONVERSION_BASED_UNIT('INCH',#9999)", "SI_UNIT($,.RADIAN.)",
])
def test_active_length_units_require_a_resolvable_scale(faceted, bad_unit):
    faceted.write_text(faceted.read_text().replace("SI_UNIT(.MILLI.,.METRE.)", bad_unit))
    with pytest.raises(StepIntegrityError, match="length unit"):
        load_3d_mesh_from_file(faceted)


def test_inch_single_part_and_assembly_translation_units(faceted):
    original = faceted.read_text()
    inch = original.replace(
        "#9 = ( LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.) );",
        "#900=(LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.));\n"
        "#901=LENGTH_MEASURE_WITH_UNIT(LENGTH_MEASURE(25.4),#900);\n"
        "#9=(CONVERSION_BASED_UNIT('INCH',#901) LENGTH_UNIT() NAMED_UNIT(#902));\n"
        "#902=DIMENSIONAL_EXPONENTS(1.,0.,0.,0.,0.,0.,0.);",
    )
    faceted.write_text(inch)
    assert load_3d_mesh_from_file(faceted).actual_bbox_mm()[3] == pytest.approx(254.)
    usage = "DATA;\n#903=NEXT_ASSEMBLY_USAGE_OCCURRENCE('1','','',#904,#905,$);"
    faceted.write_text(inch.replace("DATA;", usage))
    validate_step_source(faceted)
    faceted.write_text(original.replace("DATA;", usage).replace(".MILLI.", ".MICRO."))
    with pytest.raises(StepIntegrityError, match="placement units"):
        validate_step_source(faceted)


def test_unresolved_assembly_usage_cannot_be_flattened_to_one_part(faceted):
    faceted.write_text(faceted.read_text().replace("DATA;", "DATA;\n#900=ASSEMBLY_COMPONENT_USAGE('1','','',#20,#21,$);"))
    with pytest.raises(StepIntegrityError, match="assembly usage"):
        validate_step_source(faceted)


def _transform_file(tmp_path, suffix):
    path = tmp_path / "item.stp"
    path.write_text(
        "ISO-10303-21;DATA;\n"
        "#1=(LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.));\n"
        "#2=CARTESIAN_POINT('',(0.,0.,0.));\n"
        "#3=DIRECTION('',(0.,1.,0.));\n"
        "#4=DIRECTION('',(2.,0.,0.));\n"
        "#5=AXIS2_PLACEMENT_3D('',#2,$,$);\n"
        f"#6=AXIS2_PLACEMENT_3D('',#2{suffix});\n"
        "#7=item_defined_transformation('', '', #5,\n #6);\n"
        "ENDSEC;END-ISO-10303-21;\n", encoding="ascii",
    )
    return path


@pytest.mark.parametrize("suffix", ["", ",#3", ",#3,$", ",#3,#3", ",#3,#999"])
def test_broken_placements_cannot_reach_step_or_xcaf_transfer(tmp_path, monkeypatch, suffix):
    from cad_skill_core.modeling3d import step_xcaf
    from cad_skill_core.modeling3d.step_integrity import validate_step_placement_axes

    path = _transform_file(tmp_path, suffix)
    monkeypatch.setattr(step_xcaf, "_is_xcaf_ocp_available", lambda: True)
    monkeypatch.setattr(step_xcaf, "_read_step_with_ocp_xcaf", lambda *a, **k: pytest.fail("unsafe transfer"))
    for read in (validate_step_source, validate_step_placement_axes, step_xcaf.read_step_xcaf_assembly):
        with pytest.raises(StepIntegrityError, match="placement axis"):
            read(path)


def test_low_level_step_readers_check_placement_before_opening_kernel(tmp_path, monkeypatch):
    kernel = pytest.importorskip("OCP.STEPControl")
    from cad_skill_core.modeling3d.exporters import _tessellate_step_parts_via_ocp
    from cad_skill_core.modeling3d.step_brep import read_step

    path = _transform_file(tmp_path, "")
    monkeypatch.setattr(kernel, "STEPControl_Reader", lambda: pytest.fail("unsafe transfer"))
    for read in (read_step, _tessellate_step_parts_via_ocp):
        with pytest.raises(StepIntegrityError, match="placement axis"):
            read(path)


def test_valid_default_and_nonunit_axes_with_comments_are_preserved(tmp_path):
    from cad_skill_core.modeling3d.step_integrity import validate_step_placement_axes

    path = _transform_file(tmp_path, ",#3,/* ignore AXIS2_PLACEMENT_3D('','#2) */#4")
    validate_step_source(path)
    validate_step_placement_axes(path)


def test_step_placement_probe_cannot_miss_a_split_token(tmp_path):
    from cad_skill_core.modeling3d.step_integrity import validate_step_placement_axes

    path = _transform_file(tmp_path, "")
    raw = path.read_bytes()
    index = raw.index(b"item_defined_transformation")
    path.write_bytes(raw[:index] + b" " * (1024 * 1024 - index - 1) + raw[index:])
    with pytest.raises(StepIntegrityError, match="placement axis"):
        validate_step_placement_axes(path)


def test_open_and_incomplete_faceted_shells_are_rejected_even_without_ocp(faceted):
    original = faceted.read_text()
    faceted.write_text(original.replace("CLOSED_SHELL", "OPEN_SHELL"))
    with pytest.raises(StepIntegrityError, match="open shell"):
        validate_step_source(faceted)
    faceted.write_text(re.sub(r"(CLOSED_SHELL\('',\()#\d+,", r"\1", original))
    with pytest.raises(StepIntegrityError, match="open or non-manifold"):
        load_3d_mesh_from_file(faceted)


@pytest.mark.parametrize("auxiliary", ["edge", "shell", "multi"])
def test_every_step_root_is_accounted_for(tmp_path, auxiliary):
    pytest.importorskip("OCP.STEPControl")
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeFace
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt, gp_Pln, gp_Dir
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from cad_skill_core.modeling3d.step_brep import read_step, _solid_volumes

    path = tmp_path / "roots.step"
    writer = STEPControl_Writer()
    writer.Transfer(BRepPrimAPI_MakeBox(20., 12., 6.).Shape(), STEPControl_AsIs)
    if auxiliary == "edge":
        extra = BRepBuilderAPI_MakeEdge(gp_Pnt(100., 0., 0.), gp_Pnt(120., 0., 0.)).Edge()
    elif auxiliary == "shell":
        plane = gp_Pln(gp_Pnt(100., 0., 0.), gp_Dir(1., 2., 3.))
        extra = BRepBuilderAPI_MakeFace(plane, 0., 12., 0., 8.).Face()
    else:
        extra = BRepPrimAPI_MakeBox(gp_Pnt(50., 0., 0.), 18., 10., 3.).Shape()
    writer.Transfer(extra, STEPControl_AsIs)
    writer.Write(str(path))
    shape = read_step(path)
    if auxiliary == "shell":
        for check in (lambda: validate_step_shape(shape), lambda: validate_step_source(path), lambda: read_assembly_step_parts(path)):
            with pytest.raises(StepIntegrityError):
                check()
        return
    validate_step_source(path)
    checked = validate_step_shape(shape)
    assert (checked is shape) == (auxiliary == "multi")
    expected = [540, 1440] if auxiliary == "multi" else [1440]
    assert _solid_volumes(checked, "test") == pytest.approx(expected)
    parts = read_assembly_step_parts(path)
    assert len(parts) == len(expected)
    assert max(tris[:, :, 0].max() for tris, _ in parts.values()) == (68 if auxiliary == "multi" else 20)
