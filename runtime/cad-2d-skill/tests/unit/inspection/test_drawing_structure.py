"""Read-back tests for the revision inventory and legacy audit entry points."""
from hashlib import sha256

import ezdxf
from ezdxf import dynblkhelper, xref

from cad_skill_core.inspection.legacy_audit import audit_legacy_dxf
from cad_skill_core.revision.workflow import inventory_drawing


def test_intake_maps_xref_and_dynamic_insert_owners_and_sheet_viewports(tmp_path):
    doc = ezdxf.new("R2013")
    # Preserve a Windows project path verbatim, even on POSIX and with no backing file.
    recorded_path = r"..\underlays\Building A.dwg"
    xref.define(doc, "Building", recorded_path)
    xref.define(doc, "SURVEY", "survey.dwg", overlay=True)
    container = doc.blocks.new("Detail")
    nested = container.add_blockref("BUILDING", (10, 5), dxfattribs={"rotation": 45, "xscale": 0.5})
    doc.modelspace().add_blockref("Detail", (0, 0))

    definition = doc.blocks.new("Door")
    variant = doc.blocks.new("*U21")
    anonymous = doc.blocks.new("*U22")
    for appid in (dynblkhelper.AcDbDynamicBlockGUID, dynblkhelper.AcDbBlockRepBTag):
        doc.appids.add(appid)
    definition.block_record.set_xdata(dynblkhelper.AcDbDynamicBlockGUID, [(1000, "guid")])
    variant.block_record.set_xdata(dynblkhelper.AcDbBlockRepBTag, [(1005, definition.block_record_handle)])
    door = doc.modelspace().add_blockref(variant.name, (20, 5))
    doc.modelspace().add_blockref(anonymous.name, (30, 5))

    sheet = doc.layouts.new("Detail Sheet")
    survey = sheet.add_blockref("Survey", (0, 0))
    vp = sheet.add_viewport(center=(50, 25), size=(100, 50), view_center_point=(500, 250),
                            view_height=1000, dxfattribs={"view_twist_angle": 0.3})
    sheet.add_viewport(center=(160, 25), size=(80, 60), view_center_point=(60, 40),
                       view_height=300)
    doc.layouts.new("Blank")
    source = tmp_path / "mixed.dxf"
    doc.saveas(source)
    before = sha256(source.read_bytes()).hexdigest()

    inv = inventory_drawing(source)
    info = inv["drawing_structure"]
    assert audit_legacy_dxf(source).to_dict()["drawing_structure"] == info
    assert inv["sha256"] == sha256(source.read_bytes()).hexdigest() == before
    blocks = {block["name"]: block for block in info["blocks"]}
    assert blocks["Building"]["xref"] == {"path": recorded_path, "mode": "attachment"}
    assert blocks["SURVEY"]["xref"]["mode"] == "overlay"
    ref = blocks["Building"]["references"][0]
    assert (ref["handle"], ref["owner_kind"], ref["owner_name"]) == (nested.dxf.handle, "block", "Detail")
    assert ref["insert_ocs"] == [10, 5, 0]
    assert ref["rotation_degrees"] == 45 and ref["scale_xyz"] == [0.5, 1, 1]
    assert blocks["SURVEY"]["references"][0]["handle"] == survey.dxf.handle
    assert blocks["SURVEY"]["references"][0]["owner_name"] == "Detail Sheet"
    assert blocks["Door"]["dynamic"]["role"] == "definition"
    assert blocks["*U21"]["dynamic"]["definition_name"] == "Door"
    assert blocks["*U21"]["references"][0]["handle"] == door.dxf.handle
    assert "dynamic" not in blocks["*U22"]

    sheets = {entry["name"]: entry["viewports"] for entry in info["paper_layouts"]}
    assert "Model" not in sheets
    floating = [v for v in sheets["Detail Sheet"] if v["role"] == "model_view"]
    assert len(floating) == 2
    view = next(v for v in floating if v["handle"] == vp.dxf.handle)
    assert view["paper_center"] == [50, 25]
    assert view["model_view_center_dcs"] == [500, 250]
    assert view["model_to_paper_scale"] == 0.05
    assert view["view_twist_degrees"] == 0.3
    assert all(v["role"] == "paper_overall" for v in sheets["Blank"])


def test_unresolved_dynamic_representation_retains_evidence(tmp_path):
    doc = ezdxf.new()
    variant = doc.blocks.new("*U9")
    doc.appids.add(dynblkhelper.AcDbBlockRepBTag)
    variant.block_record.set_xdata(dynblkhelper.AcDbBlockRepBTag, [(1005, "FFFF")])
    doc.modelspace().add_blockref("*U9", (0, 0))
    path = tmp_path / "broken-reference.dxf"
    doc.saveas(path)
    info = audit_legacy_dxf(path).to_dict()["drawing_structure"]
    variant_report = next(block for block in info["blocks"] if block["name"] == "*U9")
    assert variant_report["dynamic"]["definition_handle"] == "FFFF"
    assert variant_report["dynamic"]["definition_name"] is None
