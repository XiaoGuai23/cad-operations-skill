"""Assembly projection uses declared product identities and complete instance paths."""

import csv
import json
from pathlib import Path
import re
import sys

import numpy as np
import pytest

from cad_skill_core.modeling3d import projected_assembly as assembly
from cad_skill_core.modeling3d.exporters import export_assembly_step, export_step
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D
from cad_skill_core.modeling3d.step_xcaf import export_xcaf_step_assembly


def _part(width):
    return build_solid_mesh(Box3D(kind="box", width=width, depth=8, height=4, source_id="s"))


def _assembly(tmp_path):
    return export_xcaf_step_assembly(
        tmp_path / "pair.stp", root_name="支承组件",
        parts={
            "A": {"name": "支架", "mesh": _part(6), "material": "45钢"},
            "B": {"name": "支架", "mesh": _part(12), "material": "HT250"},
        },
        subassemblies={"分组": [
            {"target": "A", "instance_name": "甲", "translate": (0, 3, 2)},
            {"target": "B", "instance_name": "乙", "translate": (30, 0, 0)},
        ]},
        root_occurrences=[
            {"target": "分组", "instance_name": "左组"},
            {"target": "分组", "instance_name": "右组", "translate": (100, 0, 0), "x_dir": (0, 1, 0)},
        ],
    )


def test_sheet_table_is_complete_or_deferred_to_full_bom(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "OCP", None)
    report = assembly.inspect_projected_assembly(_assembly(tmp_path))
    rows = assembly.build_assembly_table(report)
    assert len(rows) == len({item["item"].casefold() for item in rows}) == 2
    for item, row in zip(rows, report["bom_rows"], strict=True):
        assert "支架" in item["item"] and row["definition_id"] in item["item"]
        assert item["quantity"] == 2 and item["source_id"] == "hlr-3d-src"
        assert item["material"] == row["material"]
    assert not assembly.build_assembly_table(report, max_rows=1)
    assert not assembly.build_assembly_table({**report, "structure_complete": False})
    row = report["bom_rows"][0]
    large = [{**row, "item_no": n, "definition_id": f"#{n}"} for n in range(1, 8)]
    assert not assembly.build_assembly_table({**report, "unique_part_count": 7, "total_leaf_instances": 14, "bom_rows": large})
    row["material"] = "超长材料" * 10
    assert not assembly.build_assembly_table(report)
    row["material"] = None
    assert assembly.build_assembly_table(report)[0]["material"] is None
    row["part_name"] = "长名称" * 30
    assert not assembly.build_assembly_table(report)
    paths = assembly.publish_projected_assembly(report, tmp_path)
    assert json.loads(Path(paths["bom_json_path"]).read_text("utf-8"))["bom_rows"] == report["bom_rows"]
    with Path(paths["bom_csv_path"]).open(encoding="utf-8-sig") as source:
        _, first, _ = csv.reader(source)
        assert row["part_name"] in first


@pytest.mark.parametrize("mode", ["python", "ocp"])
def test_projected_sheet_checks_all_four_cells_and_excludes_unbound_leaders(tmp_path, monkeypatch, mode):
    import ezdxf

    from cad_skill_core.inspection.checks import _MeasuredEntity, _assembly_issues
    from cad_skill_core.layout.plan import is_external_assembly_bom, plan_layout
    from cad_skill_core.modeling3d.hlr_projector import project_external_3d_file_to_2d
    from cad_skill_core.schema.models import DrawingSpec
    from cad_skill_core.standards.profile import load_standard

    if mode == "python":
        monkeypatch.setitem(sys.modules, "OCP", None)
    else:
        pytest.importorskip("OCP.STEPCAFControl")
    result = project_external_3d_file_to_2d(_assembly(tmp_path), tmp_path / "sheet")
    assert result["assembly"]["geometry_engine"] == ("ocp_step" if mode == "ocp" else "faceted_world_transforms")
    audit = json.loads(Path(result["audit_path"]).read_text("utf-8"))
    assert result["dxf_path"] and result["on_sheet_bom_count"] == 2, audit["issues"]
    document = ezdxf.readfile(result["dxf_path"])
    assert not document.modelspace().query("LEADER")
    spec_path = Path(result["task_dir"]) / "work" / "drawing-spec.json"
    spec = DrawingSpec.model_validate_json(spec_path.read_text("utf-8"))
    assert is_external_assembly_bom(spec)
    plan = plan_layout(spec, load_standard("gb-mechanical"))
    measured = {
        record["annotation_id"]: _MeasuredEntity(document.entitydb[record["handles"][0]], None, None, None)
        for record in audit["semantic_inventory"] if record.get("item_no")
    }
    assert len(measured) == 8
    assert not _assembly_issues(spec, plan, measured)
    for suffix in ("item", "description", "qty", "material"):
        entity = measured[f"parts-1-{suffix}"].entity
        original = entity.dxf.text
        entity.dxf.text = "wrong"
        issue, = _assembly_issues(spec, plan, measured)
        assert issue.code == "SEMANTIC_ASSEMBLY_CONSISTENCY" and entity.dxf.handle in issue.entity_handles
        entity.dxf.text = original
    for marker, filename in ((False, "pair.stp"), ("true", "pair.stp"), (True, "other.stp")):
        spec.geometry.parameters.update(external_assembly_bom=marker, projected_from_3d_file=filename)
        assert not is_external_assembly_bom(spec)
        assert _assembly_issues(spec, plan, measured)
        ordinary = plan_layout(spec, load_standard("gb-mechanical"))
        assert any(a.annotation_id == "balloon-1-leader" for a in ordinary.annotations)


@pytest.mark.parametrize("mode", ["python", "ocp"])
def test_reused_subassembly_keeps_definition_ids_and_parent_rotation(tmp_path, monkeypatch, mode):
    if mode == "python":
        monkeypatch.setitem(sys.modules, "OCP", None)
    else:
        pytest.importorskip("OCP.STEPCAFControl")
    path = _assembly(tmp_path)
    before = path.read_bytes()
    report = assembly.inspect_projected_assembly(path)
    assert report["unique_part_count"] == 2 and report["total_leaf_instances"] == 4
    assert len({row["definition_id"] for row in report["bom_rows"]}) == 2
    assert [(row["part_name"], row["quantity"], row["material"]) for row in report["bom_rows"]] == [
        ("支架", 2, "45钢"), ("支架", 2, "HT250")
    ]
    assert len({tuple(o["occurrence_path"]) for o in report["occurrences"]}) == 4
    last = report["occurrences"][-1]
    assert last["path"] == "支承组件/右组/乙"
    assert np.array(last["world_transform_4x4"])[:3, 3] == pytest.approx((100, 30, 0))
    mesh = assembly.load_projected_assembly_mesh(path, report)
    assert report["geometry_status"] == "loaded" and report["solid_count"] == 4
    assert report["geometry_engine"] == ("ocp_step" if mode == "ocp" else "faceted_world_transforms")
    assert mesh.actual_bbox_mm() == pytest.approx((-3, -4, 0, 104, 36, 6))
    assert mesh.signed_volume_mm3() == pytest.approx(2 * (6 + 12) * 8 * 4)
    assert path.read_bytes() == before


def test_single_part_and_multibody_solids_are_not_boms(tmp_path, monkeypatch):
    def should_not_read(*args):
        pytest.fail("Single-part files should not enter XCAF")

    monkeypatch.setattr(assembly.xc, "read_step_xcaf_assembly", should_not_read)
    single = export_step(_part(14), tmp_path / "single.step")
    multi = export_assembly_step([("Top", _part(10)), ("Bottom", _part(20))], tmp_path / "two.step")
    assert assembly.inspect_projected_assembly(single) is None
    assert assembly.inspect_projected_assembly(multi) is None
    assert assembly.inspect_projected_assembly(tmp_path / "ignored.glb") is None


def test_unknown_placement_and_absent_component_prevent_projection(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "OCP", None)
    path = _assembly(tmp_path)
    raw = path.read_text(encoding="ascii")
    incomplete = re.sub(r"^#\d+ = CONTEXT_DEPENDENT_SHAPE_REPRESENTATION.*$", "", raw, count=1, flags=re.M)
    path.write_text(incomplete, encoding="ascii")
    report = assembly.inspect_projected_assembly(path)
    assert report["occurrences"][0]["world_transform_4x4"] is None
    assert report["warnings"] and report["status"] == "partial"
    with pytest.raises(ValueError, match="transforms"):
        assembly.load_projected_assembly_mesh(path, report)
    assert report["geometry_status"] == "failed"
    path.write_text(re.sub(r"^#\d+ = SHAPE_DEFINITION_REPRESENTATION.*$", "", raw, count=1, flags=re.M), encoding="ascii")
    report = assembly.inspect_projected_assembly(path)
    assert any("缺少" in w for w in report["warnings"])
    with pytest.raises(ValueError, match="geometry"):
        assembly.load_projected_assembly_mesh(path, report)


@pytest.mark.parametrize("directions", ["", ",#12", ",$,#13", ",#12,$", ",#12,#13,#13"])
def test_truncated_or_partly_defaulted_axes_cannot_place_descendants(tmp_path, monkeypatch, directions):
    monkeypatch.setitem(sys.modules, "OCP", None)
    path = _assembly(tmp_path)
    raw = path.read_text(encoding="ascii")
    # Change only the rotated parent, preserving the other use of the same subassembly.
    target = re.findall(r"AXIS2_PLACEMENT_3D\('',#\d+,#\d+,#\d+\)", raw)[-1]
    path.write_text(raw.replace(target, target.rsplit(",", 2)[0] + directions + ")"), encoding="ascii")
    report = assembly.inspect_projected_assembly(path)
    assert [o["transform_status"] for o in report["occurrences"]] == ["declared"] * 2 + ["unknown"] * 2
    assert report["status"] == "partial" and report["occurrences"][-1]["world_transform_4x4"] is None
    with pytest.raises(ValueError, match="transforms"):
        assembly.load_projected_assembly_mesh(path, report)


@pytest.mark.parametrize("x_ratio", ["0.,0.,0.", "0.,0.,1.", "0.,1.E-12,0.", "0.,1.,1.E15", "0.,1.E-13,1.E-7"])
def test_unusable_direction_cannot_be_replaced_by_a_default_axis(tmp_path, monkeypatch, x_ratio):
    monkeypatch.setitem(sys.modules, "OCP", None)
    path = _assembly(tmp_path)
    raw = path.read_text(encoding="ascii")
    old = "DIRECTION('',(0.000000,1.000000,0.000000))"
    assert old in raw
    path.write_text(raw.replace(old, f"DIRECTION('',({x_ratio}))"), encoding="ascii")
    report = assembly.inspect_projected_assembly(path)
    assert report["status"] == "partial" and report["occurrences"][-1]["world_transform_4x4"] is None
    with pytest.raises(ValueError, match="transforms"):
        assembly.load_projected_assembly_mesh(path, report)


def test_overflowing_direction_rejected_before_transfer(tmp_path, monkeypatch):
    path = _assembly(tmp_path)
    raw = path.read_text(encoding="ascii")
    path.write_text(raw.replace("DIRECTION('',(0.,0.,1.))", "DIRECTION('',(0.,0.,1.E250))"), encoding="ascii")
    monkeypatch.setattr(assembly.xc, "read_step_xcaf_assembly", lambda _: pytest.fail("unsafe transfer"))
    with pytest.raises(ValueError, match="placement direction"):
        assembly.inspect_projected_assembly(path)


@pytest.mark.parametrize("mode", ["python", "ocp"])
def test_truncated_rotation_never_reaches_sheet_output(tmp_path, monkeypatch, mode):
    from cad_skill_core.modeling3d.hlr_projector import project_external_3d_file_to_2d

    if mode == "python":
        monkeypatch.setitem(sys.modules, "OCP", None)
    else:
        pytest.importorskip("OCP.STEPCAFControl")
    path = _assembly(tmp_path)
    raw = path.read_text(encoding="ascii")
    target = re.findall(r"AXIS2_PLACEMENT_3D\('',#\d+,#\d+,#\d+\)", raw)[-1]
    path.write_text(raw.replace(target, target.rsplit(",", 2)[0] + ")"), encoding="ascii")
    before = path.read_bytes()
    output = tmp_path / "sheet"
    monkeypatch.setattr(assembly.xc, "_read_step_with_ocp_xcaf", lambda *a, **k: pytest.fail("unsafe transfer"))
    with pytest.raises(ValueError, match="placement axis|transforms|inconsistent"):
        project_external_3d_file_to_2d(path, output)
    assert not output.exists() and path.read_bytes() == before


def test_explicit_default_axes_and_non_unit_directions_remain_usable(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "OCP", None)
    path = _assembly(tmp_path)
    raw = path.read_text(encoding="ascii")
    default = "AXIS2_PLACEMENT_3D('',#11,#12,#13)"
    assert default in raw
    raw = raw.replace(default, "AXIS2_PLACEMENT_3D('',#11,$,$)")
    raw = raw.replace("DIRECTION('',(0.000000,1.000000,0.000000))", "DIRECTION('',(0.,7.,2.))")
    path.write_text(raw, encoding="ascii")
    report = assembly.inspect_projected_assembly(path)
    assert all(o["transform_status"] == "declared" for o in report["occurrences"])
    assert assembly.load_projected_assembly_mesh(path, report).actual_bbox_mm() == pytest.approx((-3, -4, 0, 104, 36, 6))


@pytest.mark.parametrize("entry,value", [((0, 0), -1.0), ((0, 0), 0.0), ((1, 0), 0.001), ((3, 1), 1.0)])
def test_only_proper_rigid_matrices_are_usable_after_readback(tmp_path, monkeypatch, entry, value):
    monkeypatch.setitem(sys.modules, "OCP", None)
    path = _assembly(tmp_path)
    result = assembly.xc.read_step_xcaf_assembly(path)
    matrix = result["occurrences"][0]["world_transform_4x4"]
    matrix[entry[0]][entry[1]] = value
    monkeypatch.setattr(assembly.xc, "read_step_xcaf_assembly", lambda _: result)
    report = assembly.inspect_projected_assembly(path)
    assert report["occurrences"][0]["world_transform_4x4"] is None
    with pytest.raises(ValueError, match="transforms"):
        assembly.load_projected_assembly_mesh(path, report)


def test_rounded_placements_are_usable_but_rechecked_before_meshing(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "OCP", None)
    path = _assembly(tmp_path)
    raw = path.read_text(encoding="ascii")
    raw = raw.replace("DIRECTION('',(0.000000,1.000000,0.000000))", "DIRECTION('',(1.,1.,0.))")
    path.write_text(raw, encoding="ascii")
    report = assembly.inspect_projected_assembly(path)
    pose = report["occurrences"][-1]["world_transform_4x4"]
    assert pose[0][0] == 0.707107
    assembly.load_projected_assembly_mesh(path, report)
    pose[0][0] += 0.001
    with pytest.raises(ValueError, match="transforms"):
        assembly.load_projected_assembly_mesh(path, report)


def test_bom_csv_and_json_are_independent_and_non_overwriting(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "OCP", None)
    path = export_xcaf_step_assembly(
        tmp_path / "fixture.step", root_name="工装", parts={"P": {"name": "=2+2", "mesh": _part(10)}},
        root_occurrences=[{"target": "P", "instance_name": "上座"}],
    )
    original = path.read_text(encoding="ascii")
    path.write_text(original.replace("PRODUCT('=2+2'", "PRODUCT('BR-011'"), encoding="ascii")
    report = assembly.inspect_projected_assembly(path)
    row = report["bom_rows"][0]
    assert row["material"] is None and row["material_status"] == "unknown"
    assert row["part_number"] == "BR-011" and row["part_name"] == "=2+2"
    first = assembly.publish_projected_assembly(report, tmp_path)
    second = assembly.publish_projected_assembly(report, tmp_path)
    assert set(first.values()).isdisjoint(second.values())
    saved = Path(first["bom_csv_path"])
    assert saved.read_bytes().startswith(b"\xef\xbb\xbf")
    with saved.open(encoding="utf-8-sig", newline="") as stream:
        item = next(csv.DictReader(stream))
    assert item["名称"] == "'=2+2" and item["件号"] == "BR-011"
    assert json.loads(Path(first["bom_json_path"]).read_text(encoding="utf-8")) == report
    path.write_bytes(b"edited after inspection")
    with pytest.raises(ValueError, match="changed"):
        assembly.load_projected_assembly_mesh(path, report)


def test_external_analytic_step_components_need_a_working_kernel(tmp_path, monkeypatch):
    """An independent writer provides actual cylindrical faces, not meshed cylinders."""
    pytest.importorskip("OCP.STEPCAFControl")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPCAFControl import STEPCAFControl_Writer
    from OCP.STEPControl import STEPControl_AsIs
    from OCP.TCollection import TCollection_ExtendedString
    from OCP.TDataStd import TDataStd_Name
    from OCP.TDocStd import TDocStd_Document
    from OCP.TopLoc import TopLoc_Location
    from OCP.XCAFDoc import XCAFDoc_DocumentTool
    from OCP.gp import gp_Trsf, gp_Vec

    doc = TDocStd_Document(TCollection_ExtendedString("MDTV-XCAF"))
    tool = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
    root = tool.NewShape()
    block = tool.AddShape(BRepPrimAPI_MakeBox(10, 12, 20).Shape(), False)
    pin = tool.AddShape(BRepPrimAPI_MakeCylinder(6, 15).Shape(), False)
    for label, name in ((root, "Assembly"), (block, "Block"), (pin, "Pin")):
        TDataStd_Name.Set_s(label, TCollection_ExtendedString(name))
    for part, x in ((block, 0), (pin, 40), (pin, 100)):
        transform = gp_Trsf()
        transform.SetTranslation(gp_Vec(x, 0, 0))
        tool.AddComponent(root, part, TopLoc_Location(transform))
    tool.UpdateAssemblies()
    path = tmp_path / "pins.step"
    writer = STEPCAFControl_Writer()
    writer.SetNameMode(True)
    assert writer.Transfer(doc, STEPControl_AsIs)
    assert writer.Write(str(path)) == IFSelect_RetDone
    report = assembly.inspect_projected_assembly(path)
    assert {r["part_name"]: r["quantity"] for r in report["bom_rows"]} == {"Block": 1, "Pin": 2}
    assert assembly.load_projected_assembly_mesh(path, report).actual_bbox_mm() == pytest.approx((0, -6, 0, 106, 12, 20))
    monkeypatch.setitem(sys.modules, "OCP", None)
    fallback = assembly.inspect_projected_assembly(path)
    assert fallback["total_leaf_instances"] == 3
    with pytest.raises(ValueError, match="OpenCASCADE"):
        assembly.load_projected_assembly_mesh(path, fallback)


def test_small_assembly_auto_enlargement_preserves_quantities_and_lengths(tmp_path):
    import ezdxf
    from cad_skill_core.modeling3d.hlr_projector import project_external_3d_file_to_2d

    shape = build_solid_mesh(Box3D(kind="box", width=8., depth=19.4, height=16.95, source_id="body"))
    path = export_xcaf_step_assembly(
        tmp_path / "small.step", root_name="风机试件",
        parts={"shell": {"name": "壳体", "mesh": shape}},
        root_occurrences=[{"target": "shell", "instance_name": "左壳体"},
                          {"target": "shell", "instance_name": "右壳体", "translate": (23.25, 0, 0)}],
    )
    r = project_external_3d_file_to_2d(path, tmp_path / "result")
    assert r["scale"] == "5:1" and r["drawing_type"] == "assembly"
    assert r["assembly"]["total_leaf_instances"] == 2 and r["on_sheet_bom_count"] == 1
    doc = ezdxf.readfile(r["dxf_path"])
    dims = doc.modelspace().query("DIMENSION")
    assert sorted(d.get_measurement() * d.override().get("dimlfac") for d in dims) == pytest.approx(
        [16.95, 19.4, 31.25])


def test_shaft_request_declines_a_nested_step_before_meshing(tmp_path, monkeypatch):
    from cad_skill_core.modeling3d.hlr_projector import project_external_3d_file_to_2d

    path = _assembly(tmp_path)
    monkeypatch.setattr(assembly, "load_projected_assembly_mesh", lambda *_: pytest.fail("meshed an assembly"))
    with pytest.raises(ValueError, match="single part"):
        project_external_3d_file_to_2d(path, tmp_path / "sheet", review_shaft_diameter=True)
    assert not (tmp_path / "sheet").exists()
