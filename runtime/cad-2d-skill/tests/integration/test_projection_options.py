"""Cross-entry-point regressions for off-origin STEP models and projection failures."""

import json
from pathlib import Path
import struct

import ezdxf
from fastapi.testclient import TestClient
import pytest

from cad_skill_core.cli import main
from cad_skill_core.mcp.http_app import create_mcp_http_app
from cad_skill_core.mcp.registry import call_mcp_tool
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox
from cad_skill_core.modeling3d import catia_input, hlr_projector
from cad_skill_core.modeling3d.exporters import export_assembly_step, transform_solid_mesh
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D
from cad_skill_core.modeling3d.step_hlr import normalize_projection_options, project_step_analytic_views


@pytest.fixture
def part(tmp_path):
    mesh = build_solid_mesh(Box3D(kind="box", width=40, depth=20, height=10, source_id="part"))
    path = tmp_path / "offset.STP"
    export_assembly_step([("Offset", transform_solid_mesh(mesh, translate=(75, 65, 7)))], path)
    return path


def test_analytic_front_sections_use_model_frame_and_keep_view_order(part, tmp_path, capsys):
    assert main(["project-3d", str(part), "--action", "project-analytic-hlr", "--section", "full",
                 "--views", "top", "front", "top", "left", "--out", str(tmp_path / "out"), "--json"]) == 0
    full = json.loads(capsys.readouterr().out)
    assert full["view_order"] == ["top", "front", "left"]
    assert full["y_plane_mm"] == pytest.approx(65)
    assert full["scale"] == "1:1" and full["sheet_size"] is None
    assert sum(h["area_mm2"] for h in full["section_hatches"]) == pytest.approx(400)

    args = {"action": "project_analytic_hlr", "model_path": str(part), "section_mode": "half",
            "views": ["top", "front", "left"], "y_plane": 63, "project_name": "Offset"}
    result = call_mcp_tool(MCPWorkspaceSandbox(tmp_path), "cad_project_external_3d", args)
    assert not result["isError"], result
    half = result["structuredContent"]
    assert half["section_mode"] == "half" and half["y_plane_mm"] == 63
    assert half["view_engines"]["front"] == "mesh_fallback" and half["warnings"]
    assert half["view_order"] == full["view_order"]
    assert sum(h["area_mm2"] for h in half["section_hatches"]) == pytest.approx(200)
    assert half["views"]["front"]["bbox_mm"] == pytest.approx([55, 7, 95, 17])
    doc = ezdxf.readfile(half["output_dxf_path"])
    axis, = doc.modelspace().query('LINE[layer=="FRONT_CENTER"]')
    assert axis.dxf.start.x == axis.dxf.end.x == 75
    assert doc.ezdxf_metadata()["PROJECT_NAME"] == "Offset"
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        reply = client.post("/api/v1/tasks/project-3d", json=args)
        assert reply.status_code == 200, reply.text
        assert reply.json()["y_plane_mm"] == 63
        assert reply.json()["section_hatches"] == half["section_hatches"]
        assert client.get(reply.json()["artifacts"][0]["download_url"]).status_code == 200


def test_projection_arguments_fail_before_ignoring_user_options(part):
    for views, mode, y in [([], "none", None), (["top"], "half", None),
                           (["front"], "full", float("inf")), (["front"], "none", 0)]:
        with pytest.raises(ValueError):
            normalize_projection_options(views, mode, y)
    for key, value in [("scale", "1:2"), ("sheet_size", "A1")]:
        with pytest.raises(ValueError, match="1:1"):
            project_step_analytic_views(part, **{key: value})
    with pytest.raises(ValueError, match="Y range"):
        project_step_analytic_views(part, section_mode="full", y_plane=0)


def test_sheet_options(part, tmp_path, capsys):
    assert main(["project-3d", str(part), "--out", str(tmp_path / "sheet"), "--sheet-size", "A2",
                 "--section", "half", "--y-plane", "62.5", "--scale", "1:2", "--json"]) == 0
    sheet = json.loads(capsys.readouterr().out)
    assert sheet["scale"] == "1:2" and sheet["sheet_size"] == "A2"
    assert sheet["section_metadata"]["y_plane_mm"] == 62.5
    assert sheet["view_order"] == ["front", "top", "left"]
    assert Path(sheet["dxf_path"]).is_file()
    dfm = json.loads(Path(sheet["audit_path"]).read_bytes())["dfm_audit"]
    assert dfm["basis"] == "projected_2d_screening" and not dfm["geometry_3d_verified"]


def test_catia_upload_and_projection_failure_statuses(part, tmp_path, monkeypatch):
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        overflow = client.post("/api/v1/tasks/project-3d", headers={"Content-Type": "application/json"},
                               content=b'{"model_path":"part.stp","section_mode":"full","y_plane":1e999}')
        assert overflow.status_code == 422 and "y_plane" in overflow.text
        for suffix in (".CATPart", ".cAtPrOdUcT"):
            uploaded = client.post("/api/v1/uploads/raw", params={"filename": "body" + suffix},
                                   content=b"opaque", headers={"Content-Type": "application/octet-stream"})
            assert uploaded.status_code == 200 and uploaded.json()["is_3d_model"]
            invalid = client.post("/api/v1/tasks/boolean-step", json={
                "base_path": uploaded.json()["uploaded_path"], "tool_path": str(part), "operation": "cut",
            })
            assert invalid.status_code == 422 and "CATPart" in invalid.text
        for action in ("project_hlr", "project_analytic_hlr"):
            bad = client.post("/api/v1/tasks/project-3d", json={
                "model_path": str(part), "action": action, "views": ["left"], "section_mode": "full",
            })
            assert bad.status_code == 422 and "front" in bad.text

        def failed(*args, **kwargs):
            assert kwargs["y_plane"] == 64
            return {"status": "failed", "error": "example failure", "dxf_path": None,
                    "svg_path": None, "png_path": None}

        monkeypatch.setattr(hlr_projector, "project_external_3d_file_to_2d", failed)
        response = client.post("/api/v1/tasks/project-3d", json={
            "model_path": str(part), "section_mode": "full", "y_plane": 64,
        })
        assert response.status_code == 422 and response.json()["detail"] == "example failure"


def test_projection_bom_downloads_are_scoped_to_the_current_task(part, tmp_path, monkeypatch):
    def with_bom(model_path, output_dir, **kwargs):
        output_dir.mkdir(exist_ok=True)
        dxf = output_dir / "part.dxf"
        doc = ezdxf.new()
        doc.modelspace().add_line((0, 0), (10, 10))
        doc.saveas(dxf)
        csv_file = output_dir / "bom.csv"
        json_file = output_dir / "bom.json"
        csv_file.write_bytes(b"name,count\nplate,1\n")
        json_file.write_bytes(b'{"plate":1}')
        return {"status": "passed", "dxf_path": str(dxf), "bom_json_path": str(json_file),
                "bom_csv_path": str(csv_file if kwargs["y_plane"] is None else tmp_path / "other.csv")}

    monkeypatch.setattr(hlr_projector, "project_external_3d_file_to_2d", with_bom)
    args = {"model_path": str(part)}
    mcp = call_mcp_tool(MCPWorkspaceSandbox(tmp_path), "cad_project_external_3d", args)
    assert not mcp["isError"], mcp
    assert {a["name"] for a in mcp["structuredContent"]["artifacts"]} == {"part.dxf", "bom.json", "bom.csv"}
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        reply = client.post("/api/v1/tasks/project-3d", json=args)
        assert reply.status_code == 200, reply.text
        links = {a["name"]: a["download_url"] for a in reply.json()["artifacts"]}
        for name, mime in [("bom.json", "application/json"), ("bom.csv", "text/csv")]:
            response = client.get(links[name])
            assert response.status_code == 200 and response.headers["content-type"].startswith(mime)
            assert b"plate" in response.content
        (tmp_path / "other.csv").write_text("other", encoding="utf-8")
        refused = client.post("/api/v1/tasks/project-3d", json={**args, "section_mode": "full", "y_plane": 64})
        assert refused.status_code == 422 and "bom_csv_path" in refused.text


@pytest.fixture
def product(tmp_path):
    # Compact V5 dictionary with one candidate occurrence and no verified placement.
    names = (b"ASMPRODUCT", b"Offset", b"_PartNumber", b"_Reps", b"Plate", b"Plate.1")
    table = b"".join(bytes([len(name) + 1]) + name for name in names)
    payload = b"\x7c\x02" + struct.pack("<I", 6 + len(table)) + table + b"\x34\x0aCATProduct\x9f"
    path = tmp_path / "offset.cAtPrOdUcT"
    path.write_bytes(b"V5_CFV2\0" + struct.pack(">II", 16 + len(payload), 12) + payload
                     + struct.pack(">I", 12) + b"CB__END\0")
    return path


def test_native_preflight_keeps_partial_status_without_a_task(tmp_path, product, part, capsys):
    assert main(["project-3d", str(product), "--action", "read-xcaf-bom", "--json"]) == 0
    cli = json.loads(capsys.readouterr().out)
    args = {"model_path": str(product), "action": "read_xcaf_bom"}
    sandbox = MCPWorkspaceSandbox(tmp_path)
    mcp = call_mcp_tool(sandbox, "cad_project_external_3d", args)
    assert not mcp["isError"], mcp
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        response = client.post("/api/v1/tasks/project-3d", json=args)
    assert response.status_code == 200, response.text
    for result in (cli, mcp["structuredContent"], response.json()):
        assert result["status"] == "partial" and result["assembly_ready"] is False
        assert result["instance_count"] == 1 and result["resolved_transform_count"] == 0
        assert "artifacts" not in result
    assert not list(sandbox.tasks_root.iterdir())


def test_companion_step_is_explicit_and_scoped(tmp_path, product, part, monkeypatch, capsys):
    calls = []

    def project(model_path, output_dir, **kwargs):
        calls.append((model_path, kwargs.get("companion_step_path")))
        output_dir.mkdir(parents=True, exist_ok=True)
        path = output_dir / "sheet.dxf"
        doc = ezdxf.new()
        doc.modelspace().add_line((0, 0), (10, 10))
        doc.saveas(path)
        return {"status": "partial", "task_status": "passed", "dxf_path": str(path),
                "source_import": {"review_required": True}}

    monkeypatch.setattr(hlr_projector, "project_external_3d_file_to_2d", project)
    command = ["project-3d", str(product), "--out", str(tmp_path / "cli"), "--json"]
    assert main(command) == 0
    capsys.readouterr()
    assert calls.pop() == (product, None)  # Same-name offset.STP is never auto-selected.
    assert main([*command, "--companion-step", str(part)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "partial"
    args = {"model_path": product.name, "companion_step_path": part.name}
    result = call_mcp_tool(MCPWorkspaceSandbox(tmp_path), "cad_project_external_3d", args)
    assert not result["isError"] and result["structuredContent"]["status"] == "partial"
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        reply = client.post("/api/v1/tasks/project-3d", json={
            "input_3d_path": product.name, "companion_step_path": part.name,
        })
        assert reply.status_code == 200 and reply.json()["source_import"]["review_required"] is True
        assert reply.json()["status"] == "partial"
    assert calls == [(product, part)] * 3


def test_companion_rejects_wrong_action_operand_or_root(tmp_path, product, part, monkeypatch, capsys):
    monkeypatch.setattr(hlr_projector, "project_external_3d_file_to_2d", lambda *a, **k: pytest.fail("projection"))
    for action in ("project-analytic-hlr", "read-xcaf-bom"):
        assert main(["project-3d", str(product), "--companion-step", str(part), "--action", action]) == 2
        assert "--companion-step" in capsys.readouterr().err
    sandbox = MCPWorkspaceSandbox(tmp_path)
    valid = {"model_path": str(product), "companion_step_path": str(part)}
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        for override, expected, error in [
            ({"action": "read_xcaf_bom"}, 422, "project_hlr"),
            ({"action": "project_analytic_hlr"}, 422, "project_hlr"),
            ({"model_path": str(part)}, 422, "CATProduct"),
            ({"companion_step_path": str(product)}, 422, "STEP/STP"),
            ({"tool_step_path": str(part)}, 422, "boolean"),
            ({"boolean_op": "fuse"}, 422, "boolean"),
            ({"companion_step_path": str(tmp_path.parent / "outside.step")}, 403, "escapes"),
            ({"companion_step_path": "missing.stp"}, 404, "missing.stp"),
        ]:
            args = {**valid, **override}
            result = call_mcp_tool(sandbox, "cad_project_external_3d", args)
            assert result["isError"] and error in result["structuredContent"]["error"], result
            reply = client.post("/api/v1/tasks/project-3d", json=args)
            assert reply.status_code == expected and error in reply.text, reply.text
    assert not list(sandbox.tasks_root.iterdir())


@pytest.fixture
def native_part(tmp_path):
    source = tmp_path / "native.cAtPaRt"
    marker = b"\x34\x07CATPart\x9f"
    source.write_bytes(b"V5_CFV2\0" + struct.pack(">II", 16 + len(marker), 12) + marker
                       + struct.pack(">I", 12) + b"CB__END\0")
    return source


def test_native_step_download_and_no_implicit_reference(native_part, part, tmp_path, monkeypatch):
    def reader(source, stage):
        assert source.read_bytes() == native_part.read_bytes()
        converted = stage / "converted.step"
        converted.write_bytes(part.read_bytes())
        return converted, {"step_sha256": catia_input.sha256_file(converted),
                           "native_geometry_read": True, "warnings": ["check dimensions"]}

    monkeypatch.setattr(catia_input, "_convert_part", reader)
    original = catia_input.convert_catia_part_to_step

    def conversion(source, output, **kwargs):
        assert not kwargs
        return original(source, output)

    monkeypatch.setattr(catia_input, "convert_catia_part_to_step", conversion)
    args = {"action": "convert_step", "model_path": native_part.name}
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        response = client.post("/api/v1/tasks/project-3d", json=args)
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["status"] == "partial" and data["warnings"] == ["check dimensions"]
        assert data["source_import"]["native_geometry_read"] and data["source_import"]["review_required"]
        artifact, = data["artifacts"]
        assert artifact["sha256"] == data["source_import"]["step_sha256"]
        assert artifact["path"] == data["output_step_path"]
        download = client.get(artifact["download_url"])
        assert download.status_code == 200 and download.headers["content-type"].startswith("application/step")
        assert download.content == part.read_bytes()
    with TestClient(create_mcp_http_app(tmp_path, read_only=True)) as client:
        assert client.post("/api/v1/tasks/project-3d", json=args).status_code == 403


@pytest.mark.parametrize("action", ["project_hlr", "project_analytic_hlr", "convert_step"])
def test_native_reference_is_only_forwarded_as_reference(action, native_part, part, tmp_path, monkeypatch, capsys):
    calls = []

    def run(source, output=None, **kwargs):
        calls.append((source, kwargs.get("reference_step_path")))
        assert "companion_step_path" not in kwargs
        report = {"status": "partial", "task_status": "passed", "source_import": {"review_required": True},
                  "warnings": ["check dimensions"]}
        if action == "convert_step":
            output.mkdir(parents=True, exist_ok=True)
            path = output / "converted.step"
            path.write_bytes(b"ISO-10303-21;\nEND-ISO-10303-21;")
            return {**report, "output_step_path": str(path)}
        path = kwargs.get("output_dxf_path") if action == "project_analytic_hlr" else output / "sheet.dxf"
        path.parent.mkdir(parents=True, exist_ok=True)
        doc = ezdxf.new()
        doc.modelspace().add_line((0, 0), (10, 10))
        doc.saveas(path)
        key = "output_dxf_path" if action == "project_analytic_hlr" else "dxf_path"
        return {**report, key: str(path)}

    monkeypatch.setattr(catia_input, "convert_catia_part_to_step", run)
    monkeypatch.setattr(hlr_projector, "project_external_3d_file_to_2d", run)
    monkeypatch.setattr(hlr_projector, "project_step_analytic_views", run)
    assert main(["project-3d", str(native_part), "--action", action.replace("_", "-"),
                 "--reference-step", str(part), "--out", str(tmp_path / "cli"), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "partial"
    args = {"action": action, "reference_step_path": part.name}
    result = call_mcp_tool(MCPWorkspaceSandbox(tmp_path), "cad_project_external_3d",
                           {**args, "model_path": native_part.name})
    assert not result["isError"] and result["structuredContent"]["status"] == "partial", result
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        reply = client.post("/api/v1/tasks/project-3d", json={**args, "input_3d_path": native_part.name})
        assert reply.status_code == 200 and reply.json()["status"] == "partial", reply.text
        assert reply.json()["warnings"] == ["check dimensions"]
        assert client.get(reply.json()["artifacts"][0]["download_url"]).status_code == 200
    assert calls == [(native_part, part)] * 3


def test_native_conversion_and_reference_constraints(native_part, product, part, tmp_path, monkeypatch, capsys):
    sandbox = MCPWorkspaceSandbox(tmp_path)
    args = {"action": "convert_step", "model_path": native_part.name}
    monkeypatch.setattr(catia_input, "convert_catia_part_to_step",
                        lambda *a, **kw: {"status": "partial", "output_step_path": str(part)})
    assert main(["project-3d", str(native_part), "--reference-step", str(part), "--companion-step", str(part),
                 "--out", str(tmp_path / "cli")]) == 2
    assert "mutually exclusive" in capsys.readouterr().err
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        for extra, code, message in [
            ({"model_path": product.name}, 422, "CATPart"),
            ({"model_path": part.name}, 422, "CATPart"),
            ({"boolean_op": "cut"}, 422, "boolean"),
            ({"tool_step_path": part.name}, 422, "boolean"),
            ({"companion_step_path": part.name}, 422, "companion_step_path"),
            ({"reference_step_path": native_part.name}, 422, "STEP/STP"),
            ({"reference_step_path": part.name, "action": "read_xcaf_bom"}, 422, "read_xcaf_bom"),
            ({"reference_step_path": part.name, "companion_step_path": part.name, "action": "project_hlr"},
             422, "mutually exclusive"),
            ({"reference_step_path": part.name, "model_path": product.name, "action": "project_analytic_hlr"},
             422, "CATPart"),
            ({"reference_step_path": str(tmp_path.parent / "other.step")}, 403, "escapes"),
            ({"reference_step_path": "missing.step", "action": "project_hlr"}, 404, "missing.step"),
            ({}, 403, "output_step_path"),
        ]:
            result = call_mcp_tool(sandbox, "cad_project_external_3d", {**args, **extra})
            assert result["isError"] and message in result["structuredContent"]["error"], result
            response = client.post("/api/v1/tasks/project-3d", json={**args, **extra})
            assert response.status_code == code and message in response.text, response.text
            assert "download_url" not in response.text


def test_reference_screen_keeps_native_geometry_and_blocks_mismatch(native_part, tmp_path, monkeypatch):
    """Stub only the proprietary file decode. Use real OCP solids and publication paths."""
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    def write_box(path, width):
        writer = STEPControl_Writer()
        writer.Transfer(BRepPrimAPI_MakeBox(width, 20, 10).Shape(), STEPControl_AsIs)
        writer.Write(str(path))

    decoded = tmp_path / "decoded.step"
    reference = tmp_path / "comparison.stp"
    write_box(decoded, 40)
    # A distinct byte stream for the same solid makes accidental substitution visible.
    reference.write_bytes(decoded.read_bytes() + b"\n")

    def reader(source, stage):
        converted = stage / "converted.step"
        converted.write_bytes(decoded.read_bytes())
        return converted, {"step_sha256": catia_input.sha256_file(converted), "native_geometry_read": True,
                           "geometry": catia_input._solid_evidence(converted), "warnings": ["check dimensions"]}

    monkeypatch.setattr(catia_input, "_convert_part", reader)
    args = {"model_path": native_part.name, "reference_step_path": reference.name}
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        for action in ("convert_step", "project_hlr", "project_analytic_hlr"):
            response = client.post("/api/v1/tasks/project-3d", json={**args, "action": action})
            assert response.status_code == 200, response.text
            data = response.json()
            assert data["status"] == "partial"
            info = data["source_import"]
            assert info["step_sha256"] == catia_input.sha256_file(decoded)
            assert info["reference_check"]["reference_sha256"] == catia_input.sha256_file(reference)
            assert info["reference_check"]["status"] == "metrics_match"
            assert info["reference_check"]["geometry_equivalence_verified"] is False
            if action == "convert_step":
                assert client.get(data["artifacts"][0]["download_url"]).content == decoded.read_bytes()
            else:
                assert any(a["name"].endswith(".dxf") for a in data["artifacts"])
        write_box(reference, 41)
        response = client.post("/api/v1/tasks/project-3d", json={**args, "action": "convert_step"})
        assert response.status_code == 422 and "download_url" not in response.text
        assert "volume_relative" in response.text


def test_mixed_planar_fills_are_explicit_review_only(native_part, tmp_path, capsys, monkeypatch):
    calls = []

    def reader(source, stage, **opts):
        calls.append(opts)
        assert opts == {"include_planar_fills": True}
        path = stage / "mixed.step"
        path.write_bytes(b"ISO-10303-21;\nHEADER;\n")
        return path, {"step_sha256": catia_input.sha256_file(path), "native_geometry_read": True,
                      "solid_only": False, "geometry_scope": "solid_and_planar_fills", "warnings": ["review"]}

    monkeypatch.setattr(catia_input, "_convert_part", reader)
    cmd = ["project-3d", str(native_part), "--include-planar-fills", "--json", "--out", str(tmp_path / "export")]
    assert main([*cmd, "--action", "convert-step"]) == 0
    cli = json.loads(capsys.readouterr().out)
    assert Path(cli["output_step_path"]).name == "review-with-fills.step"
    assert cli["status"] == "partial" and cli["source_import"]["solid_only"] is False
    assert main([*cmd, "--action", "project-hlr"]) == 2
    assert "include_planar_fills" in capsys.readouterr().err

    sandbox = MCPWorkspaceSandbox(tmp_path)
    args = {"model_path": native_part.name, "action": "convert_step", "include_planar_fills": True}
    mcp = call_mcp_tool(sandbox, "cad_project_external_3d", args)
    assert not mcp["isError"] and mcp["structuredContent"]["source_import"] == cli["source_import"]
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        response = client.post("/api/v1/tasks/project-3d", json=args)
        assert response.status_code == 200 and response.json()["source_import"] == cli["source_import"]
        for conflict in ({"action": "project_hlr"}, {"action": "inspect_catpart"},
                         {"reference_step_path": "ref.step"}, {"companion_step_path": "other.step"},
                         {"include_planar_fills": "true"}, {"boolean_op": "fuse"}):
            invalid = {**args, **conflict}
            assert client.post("/api/v1/tasks/project-3d", json=invalid).status_code == 422
            assert call_mcp_tool(sandbox, "cad_project_external_3d", invalid)["isError"]
    assert len(calls) == 3
