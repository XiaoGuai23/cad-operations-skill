"""Optional OCCT verification of automatic, review-only shaft callouts."""
from __future__ import annotations

import json
from pathlib import Path

import ezdxf
import pytest

from cad_skill_core.cli import main
from cad_skill_core.geometry.shaft_binding import projection_digest, validate_shaft_binding
from cad_skill_core.layout import plan_layout
from cad_skill_core.modeling3d import projected_shaft as shaft
from cad_skill_core.modeling3d.hlr_projector import project_external_3d_file_to_2d
from cad_skill_core.revision.common import sha256_file
from cad_skill_core.schema.models import DrawingSpec
from cad_skill_core.standards.profile import load_standard

pytest.importorskip("OCP.STEPControl")


def _cylinder(radius, start, length, *, offset=0, axis="Z"):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    # Off the world origin, reversed along X, otherwise positive.
    origin = [7.5, -12.25, 22.0]
    unit = [0, 0, 0]
    i = "XYZ".index(axis)
    unit[i] = -1 if i == 0 else 1
    origin[i] += start * unit[i]
    origin[(i+1) % 3] += offset
    return BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(*origin), gp_Dir(*unit)), radius, length).Shape()


def _combine(a, b, *, cut=False):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse

    op = (BRepAlgoAPI_Cut if cut else BRepAlgoAPI_Fuse)(a, b)
    assert op.IsDone()
    return op.Shape()


def _write(shape, path):
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    assert not path.exists()
    writer = STEPControl_Writer()
    assert writer.Transfer(shape, STEPControl_AsIs) == IFSelect_RetDone
    assert writer.Write(str(path)) == IFSelect_RetDone
    return path


def _blank(axis="Z", radius=10., offset=0.):
    return _combine(_cylinder(20., 0., 8., axis=axis),
                    _cylinder(radius, 8., 56., offset=offset, axis=axis))


@pytest.mark.parametrize("shape", ["eccentric", "tangent", "sleeve", "groove", "keyway", "loose", "cone"])
def test_section_rejects_false_straight_shaft_candidates(shape):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCone
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    if shape == "eccentric":
        solid = _blank(offset=3.)
    elif shape == "tangent":
        solid = _blank(offset=10.)
    elif shape == "sleeve":
        solid = _combine(_blank(), _cylinder(4., -1., 66.), cut=True)
    elif shape == "groove":
        solid = _combine(_blank(), _cylinder(20., 64., 8.))
    elif shape == "keyway":
        solid = _combine(_blank(), BRepPrimAPI_MakeBox(gp_Pnt(14., -14.25, 30.), 6., 4., 60.).Shape(), cut=True)
    elif shape == "loose":
        solid = _combine(_blank(), _cylinder(3., 70., 10.))
    else:
        taper = BRepPrimAPI_MakeCone(gp_Ax2(gp_Pnt(7.5, -12.25, 30.), gp_Dir(0, 0, 1)), 10., 6., 56.)
        solid = _combine(_cylinder(20., 0., 8.), taper.Shape())
    checked = shaft._only_solid(solid)
    if shape == "loose":
        assert checked is None
    else:
        assert checked is not None
        assert shaft._bands(checked, 2, [7.5, -12.25, 0.], 20.) == []


def test_narrow_cut_between_stations_cannot_be_bridged():
    tool = _combine(_cylinder(12., 24., .1), _cylinder(9., 23., 2.), cut=True)
    item = shaft._only_solid(_combine(_blank(), tool, cut=True))
    bands = shaft._bands(item, 2, [7.5, -12.25, 0.], 20.)
    assert len(bands) == 2
    assert all(b.hi <= 46.00001 or b.lo >= 46.09999 for b in bands)
    assert all(b.radius == 10. for b in bands)


@pytest.mark.parametrize("axis", ["X", "Y", "Z"])
def test_translated_model_binds_the_actual_orthographic_axes(tmp_path, axis):
    path = _write(_blank(axis), tmp_path / "shaft.step")
    result = project_external_3d_file_to_2d(path, tmp_path / "new", review_shaft_diameter=True)
    proof = result["dimension_metadata"]["shaft_review"]
    assert result["status"] == "partial" and proof["status"] == "measured_for_review"
    assert proof["axis"] == axis and proof["diameter_mm"] == 20.
    assert proof["step_sha256"] == sha256_file(path)
    assert len(proof["sections"]) == 3
    assert all(s["arc_count"] and s["diameter_mm"] == 20. for s in proof["sections"])
    assert all(side["max_tangent_error_mm"] <= .0003 for side in proof["side_views"])
    dimensions = ezdxf.readfile(result["dxf_path"]).modelspace().query("DIMENSION")
    assert len(dimensions) == 3 and dimensions[-1].dxf.text == "⌀<>"
    assert dimensions[-1].get_measurement() * dimensions[-1].get_dim_style().dxf.dimlfac == pytest.approx(20.)


@pytest.fixture(scope="module")
def projected(tmp_path_factory):
    folder = tmp_path_factory.mktemp("shaft")
    path = _write(_blank(), folder / "input.step")
    response = project_external_3d_file_to_2d(path, folder / "sheet", review_shaft_diameter=True)
    assert response["dimension_metadata"]["dimension_count"] == 3
    return (Path(response["task_dir"]) / "work" / "drawing-spec.json").read_bytes()


def test_saved_measurement_tolerates_a_new_sheet_title_and_scale(projected):
    spec = DrawingSpec.model_validate_json(projected)
    spec.project.name = "Reprint"
    spec.sheet.scale = "1:2"
    plan = plan_layout(spec, load_standard("gb-mechanical"))
    label, = [a for a in plan.annotations if a.shaft_diameter]
    assert label.text == "⌀20" and len(label.projection_extrema) == 4


@pytest.mark.parametrize("change", [
    "drop_key", "legacy", "drop_proof", "source", "flip_side", "missing_side",
    "stale_station", "hidden_edge", "moving_edge", "duplicate_label",
])
def test_saved_measurement_cannot_fall_back_to_view_center(projected, change):
    spec = DrawingSpec.model_validate_json(projected)
    params = spec.geometry.parameters
    meta = params["dimension_metadata"]
    proof = meta["shaft_review"]
    edge = spec.geometry.entities[proof["side_views"][1]["entity_indices"][0]]
    label = spec.dimensions[-1]
    if change == "drop_key":
        label.param_key = None
    elif change == "legacy":
        label.owner_view = label.prefix = label.orientation = None
    elif change == "drop_proof":
        del meta["shaft_review"]
    elif change == "source":
        params["source_import"]["source_sha256"] = "d" * 64
    elif change == "flip_side":
        proof["side_views"][0]["placement"] = "bottom"
    elif change == "missing_side":
        proof["side_views"].pop()
    elif change == "stale_station":
        proof["sections"][1] = proof["sections"][0].copy()
    elif change == "hidden_edge":
        edge.layer = "HIDDEN"
    elif change == "moving_edge":
        edge.start = (edge.start[0]+1, edge.start[1])
    elif change == "duplicate_label":
        spec.dimensions.append(label)
    with pytest.raises(ValueError):
        plan_layout(spec, load_standard("gb-mechanical"))
    if change in {"stale_station", "hidden_edge", "moving_edge", "source"}:
        proof["projection_sha256"] = projection_digest(spec)
        with pytest.raises(ValueError):
            validate_shaft_binding(spec)


def test_cli_requires_an_explicit_opt_in_and_preserves_existing_files(tmp_path, capsys):
    path = _write(_blank(), tmp_path / "shaft.step")
    source_hash = sha256_file(path)
    out = tmp_path / "sheets"
    argv = ["project-3d", str(path), "--out", str(out), "--json"]
    assert main(argv) == 0
    before = json.loads(capsys.readouterr().out)
    first = Path(before["dxf_path"])
    snapshot = sha256_file(first)
    assert "shaft_review" not in before["dimension_metadata"]
    assert len(ezdxf.readfile(first).modelspace().query("DIMENSION")) == 2
    assert main([*argv, "--review-shaft-diameter"]) == 0
    after = json.loads(capsys.readouterr().out)
    assert after["status"] == "partial" and after["dimension_metadata"]["dimension_count"] == 3
    assert Path(after["dxf_path"]) != first
    assert sha256_file(first) == snapshot and sha256_file(path) == source_hash


@pytest.mark.parametrize("width,scale,reason", [
    (20.025, "1:1", "missing_opposed_outlines"), (14.75, "1:5", "shaft_layout_overflow"),
    (14.75, "1:10", "shaft_layout_overflow"),
])
def test_unsafe_optional_callout_keeps_the_original_dimensions(tmp_path, width, scale, reason):
    path = _write(_blank(radius=width / 2), tmp_path / "step.stp")
    review = project_external_3d_file_to_2d(path, tmp_path / "review", review_shaft_diameter=True, scale=scale)
    assert review["status"] == "partial"
    assert review["dimension_metadata"]["shaft_review"]["reason"] == reason
    assert review["dimension_metadata"]["dimension_count"] == 2
    dims = ezdxf.readfile(review["dxf_path"]).modelspace().query("DIMENSION")
    assert len(dims) == 2 and all(d.dxf.text != "⌀<>" for d in dims)


@pytest.mark.parametrize("scale", ["1:5", "1:10"])
def test_default_sheet_keeps_the_caption_clear_on_a_small_scale(tmp_path, scale):
    path = _write(_blank(radius=7.375), tmp_path / "small.stp")
    result = project_external_3d_file_to_2d(path, tmp_path / "small", scale=scale)
    assert result["status"] != "failed" and "shaft_review" not in result["dimension_metadata"]
    dims = ezdxf.readfile(result["dxf_path"]).modelspace().query("DIMENSION")
    assert len(dims) == 2 and all(d.dxf.text != "⌀<>" for d in dims)


def test_http_and_mcp_deliver_the_same_review_measurement(tmp_path):
    from fastapi.testclient import TestClient
    from cad_skill_core.mcp.http_app import create_mcp_http_app
    from cad_skill_core.mcp.registry import call_mcp_tool
    from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox

    source = _write(_blank(), tmp_path / "shaft.step")
    checksum = sha256_file(source)
    args = {"model_path": source.name, "review_shaft_diameter": True}
    result = call_mcp_tool(MCPWorkspaceSandbox(tmp_path), "cad_project_external_3d", args)
    assert not result["isError"], result
    mcp = result["structuredContent"]
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        response = client.post("/api/v1/tasks/project-3d", json=args)
        assert response.status_code == 200, response.text
        web = response.json()
        artifact = next(a for a in web["artifacts"] if a["path"].lower().endswith(".dxf"))
        download = client.get(artifact["download_url"])
        assert download.status_code == 200 and download.content == Path(web["dxf_path"]).read_bytes()
    assert web["task_id"] != mcp["task_id"] and sha256_file(source) == checksum
    for data in (web, mcp):
        report = data["dimension_metadata"]["shaft_review"]
        assert data["status"] == "partial" and report["status"] == "measured_for_review"
        assert report["step_sha256"] == checksum and report["diameter_mm"] == 20.
        dims = ezdxf.readfile(data["dxf_path"]).modelspace().query("DIMENSION")
        assert len(dims) == 3 and dims[-1].dxf.text == "⌀<>"


@pytest.mark.parametrize("override", [
    {"review_shaft_diameter": 1}, {"review_shaft_diameter": "true"},
    {"section_mode": "half"}, {"views": ["front", "left"]},
    {"model_path": "assembly.CATProduct"}, {"action": "read_xcaf_bom"},
])
def test_mcp_and_http_decline_incompatible_shaft_requests_before_projection(tmp_path, override):
    from fastapi.testclient import TestClient
    from cad_skill_core.mcp.http_app import create_mcp_http_app
    from cad_skill_core.mcp.registry import call_mcp_tool
    from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox

    args = {"model_path": "part.step", "review_shaft_diameter": True, **override}
    source = tmp_path / args["model_path"]
    source.write_bytes(b"must not be projected")
    result = call_mcp_tool(MCPWorkspaceSandbox(tmp_path), "cad_project_external_3d", args)
    assert result["isError"] and "shaft" in result["structuredContent"]["error"].lower()
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        response = client.post("/api/v1/tasks/project-3d", json=args)
        assert response.status_code == 422 and "shaft" in response.text.lower()
    assert not list(tmp_path.rglob("*.dxf"))
    assert source.read_bytes() == b"must not be projected"


def test_long_shaft_keeps_the_last_hundredth_after_scaling(tmp_path):
    solid = _combine(_cylinder(10000., 0., 5000.), _cylinder(12345.67 / 2, 5000., 26000.))
    source = _write(solid, tmp_path / "large.step")
    result = project_external_3d_file_to_2d(source, tmp_path / "large", scale="1:500",
                                            review_shaft_diameter=True)
    assert result["status"] == "partial" and result["dimension_metadata"]["dimension_count"] == 3
    dim = ezdxf.readfile(result["dxf_path"]).modelspace().query("DIMENSION")[-1]
    assert dim.dxf.text == "⌀<>"
    assert dim.get_measurement() * dim.get_dim_style().dxf.dimlfac == pytest.approx(12345.67, abs=1e-6)
    assert any("12345.67" in item.dxf.text for item in dim.virtual_entities()
               if item.dxftype() in {"TEXT", "MTEXT"})


@pytest.mark.parametrize("change", [
    "drop_key_and_proof", "drop_file_and_proof", "drop_review_note", "replace_review_note",
    "note_source", "wrong_axial_station", "axial_station_in_head", "wrong_wall",
    "wrong_view_span", "wrong_perpendicular_axis", "false_steps", "shifted_section",
    "false_quantity", "tolerance", "extra_suffix", "second_measurement", "wrong_source",
])
def test_reprinting_cannot_silently_detach_or_relabel_a_shaft(projected, change):
    spec = DrawingSpec.model_validate_json(projected)
    params = spec.geometry.parameters
    meta = params["dimension_metadata"]
    proof = meta["shaft_review"]
    side = proof["side_views"][0]
    label = spec.dimensions[-1]
    notes = spec.requirements.technical_notes
    if change in {"drop_file_and_proof", "drop_key_and_proof"}:
        del meta["shaft_review"]
        if change == "drop_key_and_proof":
            label.param_key = None
        else:
            del params["projected_from_3d_file"]
    elif change == "drop_review_note":
        notes.pop()
    elif change == "replace_review_note":
        notes[-1].text = "已批准加工"
    elif change == "note_source":
        notes[-1].source_id = "other"
    elif change == "wrong_axial_station":
        side["inside_at_mm"] = 30.0
    elif change == "axial_station_in_head":
        for view in proof["side_views"]:
            view["inside_at_mm"] = 4.0
    elif change == "wrong_wall":
        proof["wall_interval_mm"] = [50., 80.]
    elif change == "wrong_view_span":
        side["interval_mm"][0] += 2.
    elif change == "wrong_perpendicular_axis":
        proof["axis"] = "X"
    elif change == "false_steps":
        side["placement"] = "bottom"
    elif change == "shifted_section":
        proof["sections"][0]["station_mm"] += 4.
    elif change == "false_quantity":
        meta["dimension_count"] = 2
    elif change == "tolerance":
        label.tolerance_upper = 0.1
    elif change == "extra_suffix":
        label.suffix = " h6"
    elif change == "second_measurement":
        spec.dimensions.append(label.model_copy(update={"param_key": None}))
    elif change == "wrong_source":
        label.source_id = "someone-else"
    if "shaft_review" in meta:
        # Test the independent invariants even when a spec processor updates the digest.
        proof["projection_sha256"] = projection_digest(spec)
    with pytest.raises(ValueError, match="[Ss]haft"):
        plan_layout(spec, load_standard("gb-mechanical"))


def test_reprinting_checks_arrow_space_again(projected):
    from cad_skill_core.layout import LayoutOverflowError

    spec = DrawingSpec.model_validate_json(projected)
    spec.sheet.scale = "1:10"
    with pytest.raises(LayoutOverflowError):
        plan_layout(spec, load_standard("gb-mechanical"))


@pytest.mark.parametrize("end_shape", ["square", "cone"])
def test_wider_non_cylindrical_end_must_not_hide_the_shaft_origins(tmp_path, end_shape):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCone
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    if end_shape == "square":
        end = BRepPrimAPI_MakeBox(gp_Pnt(-5.5, -25.25, 86.), 26., 26., 16.).Shape()
    else:
        end = BRepPrimAPI_MakeCone(gp_Ax2(gp_Pnt(7.5, -12.25, 86.), gp_Dir(0, 0, 1)), 10., 16., 16.).Shape()
    source = _write(_combine(_blank(), end), tmp_path / "head.step")
    result = project_external_3d_file_to_2d(source, tmp_path / "new", review_shaft_diameter=True)
    proof = result["dimension_metadata"]["shaft_review"]
    assert result["status"] == "partial" and proof["status"] == "measured_for_review"
    assert proof["diameter_mm"] == pytest.approx(20.)
    assert all(s["inside_at_mm"] == pytest.approx(36.) for s in proof["side_views"])
    dim = ezdxf.readfile(result["dxf_path"]).modelspace().query("DIMENSION")[-1]
    assert dim.override().get("dimse1") and dim.override().get("dimse2")
    assert dim.dxf.text == "⌀<>" and dim.get_measurement() == pytest.approx(20.)
    assert abs(dim.dxf.defpoint.y - dim.dxf.defpoint2.y) == pytest.approx(28.)
    spec = DrawingSpec.model_validate_json((Path(result["task_dir"]) / "work/drawing-spec.json").read_bytes())
    saved = spec.geometry.parameters["dimension_metadata"]["shaft_review"]
    for side in saved["side_views"]:
        side["inside_at_mm"] = None
    saved["projection_sha256"] = projection_digest(spec)
    with pytest.raises(ValueError, match="[Ss]haft"):
        plan_layout(spec, load_standard("gb-mechanical"))
