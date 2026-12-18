"""Cross-entry tests for explicit CATProduct components and STL placement checks."""

import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from cad_skill_core.cli import main
from cad_skill_core.mcp.http_app import create_mcp_http_app
from cad_skill_core.mcp.registry import call_mcp_tool
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox
from cad_skill_core.modeling3d import catia_assembly, catia_input
from tests.unit.modeling3d.test_catia_placement import _record_product
from tests.unit.modeling3d.test_catia_product import _fixture


_ROUTE = "/api/v1/tasks/project-3d"
_TOOL = "cad_project_external_3d"


def test_shared_options_keep_registry_exports_and_distinct_relative_inputs(tmp_path):
    from cad_skill_core.mcp import registry
    from cad_skill_core.modeling3d import catia_options

    assert registry.validate_catia_step_options is catia_options.validate_catia_step_options
    assert registry.resolve_catia_assembly_options is catia_options.resolve_catia_assembly_options
    sandbox = MCPWorkspaceSandbox(tmp_path)
    components = ["right/hub.CATPart", "left/hub.CATPart"]
    for relative in components:
        path = tmp_path / relative
        path.parent.mkdir()
        path.write_bytes(_fixture(kind=b"CATPart"))
    options = catia_options.resolve_catia_assembly_options(
        components, None, [], sandbox.resolve_readable_file,
    )
    # The assembly reader needs both paths to detect ambiguous components.
    assert options["component_paths"] == [tmp_path / p for p in components]
    assert options["assembly_stl_mm_path"] is None and options["part_stl_mm_paths"] == []


def test_part_metadata_only_without_reader_is_consistent_and_non_publishing(tmp_path, capsys, monkeypatch):
    def unavailable():
        raise RuntimeError("reader missing")

    monkeypatch.setattr(catia_input, "_cadmpeg_executable", unavailable)
    part = tmp_path / "清单.CATPart"
    before = _fixture(kind=b"CATPart")
    part.write_bytes(before)
    assert main(["project-3d", str(part), "--action", "inspect-catpart", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["action"] == "inspect-catpart" and report["status"] == "partial"
    assert report["reader_status"] == "unavailable" and report["conversion_status"] == "unknown"
    assert report["review_required"] and not report["solid_verified"] and not report["entity_counts"]
    assert "output_step_path" not in report and "artifacts" not in report
    args = {"model_path": part.name, "action": "inspect_catpart"}
    sandbox = MCPWorkspaceSandbox(tmp_path)
    result = call_mcp_tool(sandbox, _TOOL, args)
    assert not result["isError"], result
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        response = client.post(_ROUTE, json=args)
        assert response.status_code == 200, response.text
        for key, value in report.items():
            if key not in {"action", "command"}:
                assert response.json()[key] == result["structuredContent"][key] == value
    assert not list(sandbox.tasks_root.iterdir()) and part.read_bytes() == before


def test_part_inspection_never_follows_other_files(inputs, tmp_path, capsys):
    product, parts, total, meshes = inputs
    assert main(["project-3d", str(product), "--action", "inspect-catpart", "--json"]) == 2
    assert "inspect_catpart" in capsys.readouterr().err
    args = {"model_path": parts[0].name, "action": "inspect_catpart"}
    sandbox = MCPWorkspaceSandbox(tmp_path)
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        for override in [{"model_path": product.name}, {"reference_step_path": "other.step"},
                         {"companion_step_path": "other.step"}, {"component_paths": [parts[1].name]},
                         {"part_stl_mm_paths": [meshes[0].name]}, {"assembly_stl_mm_path": total.name},
                         {"tool_step_path": "tool.step"}, {"boolean_op": "cut"}]:
            result = call_mcp_tool(sandbox, _TOOL, {**args, **override})
            assert result["isError"] and "inspect_catpart" in result["structuredContent"]["error"]
            assert client.post(_ROUTE, json={**args, **override}).status_code == 422
        assert client.post(_ROUTE, json={**args, "model_path": "../escape.CATPart"}).status_code == 403
    assert not list(sandbox.tasks_root.iterdir())


@pytest.fixture
def inputs(tmp_path):
    product, assembly, meshes = _record_product(tmp_path)
    components = [tmp_path / "hub.CATPart", tmp_path / "pin.cAtPaRt"]
    for part in components:
        part.write_bytes(_fixture(kind=b"CATPart"))
    return product, components, assembly, meshes


def test_assembly_preflight_with_components_or_stls_uses_explicit_inputs(inputs, tmp_path, capsys):
    product, parts, assembly, meshes = inputs
    command = ["project-3d", str(product), "--action", "read-xcaf-bom", "--json"]
    for path in parts:
        command += ["--component", str(path)]
    assert main(command) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "partial" and "placement_check" not in report
    assert report["component_check"]["unused_files"] == [p.name for p in parts]
    assert report["component_check"]["status"] == "incomplete"

    sandbox = MCPWorkspaceSandbox(tmp_path)
    args = {"model_path": product.name, "action": "read_xcaf_bom", "assembly_stl_mm_path": assembly.name,
            "part_stl_mm_paths": [p.name for p in reversed(meshes)]}
    mcp = call_mcp_tool(sandbox, _TOOL, args)
    assert not mcp["isError"], mcp
    mesh_only = mcp["structuredContent"]
    assert "component_check" not in mesh_only
    assert mesh_only["placement_check"]["native_match_count"] == 1
    assert mesh_only["placement_check"]["units"] == "mm"
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        reply = client.post(_ROUTE, json={**args, "component_paths": [p.name for p in parts]})
        assert reply.status_code == 200, reply.text
        both = reply.json()
        assert both["status"] == "partial" and both["review_required"]
        assert both["component_check"] == report["component_check"]
        assert both["placement_check"] == mesh_only["placement_check"]
    assert not list(sandbox.tasks_root.iterdir())


def test_assembly_conversion_preserves_order_and_scopes_downloads(inputs, tmp_path, capsys, monkeypatch):
    product, parts, assembly, meshes = inputs
    calls = []
    step_bytes = b"ISO-10303-21;\nEND-ISO-10303-21;"

    def convert(path, output_dir, *, component_paths, assembly_stl_mm_path, part_stl_mm_paths):
        calls.append((path, component_paths, assembly_stl_mm_path, part_stl_mm_paths))
        output_dir.mkdir(parents=True, exist_ok=True)
        step = output_dir / "assembly.step"
        step.write_bytes(step_bytes)
        return {"status": "partial", "source_import": {"format": "catproduct", "review_required": True},
                "warnings": ["review placements"], "output_step_path": str(step)}

    monkeypatch.setattr(catia_assembly, "convert_catia_assembly_to_step", convert)
    command = ["project-3d", str(product), "--action", "convert-step", "--out", str(tmp_path / "cli"),
               "--assembly-stl-mm", str(assembly), "--json"]
    for part, mesh in zip(parts, meshes, strict=True):
        command += ["--component", str(part), "--part-stl-mm", str(mesh)]
    assert main(command) == 0
    cli = json.loads(capsys.readouterr().out)
    assert Path(cli["output_step_path"]).read_bytes() == step_bytes

    args = {"action": "convert_step", "model_path": product.name, "component_paths": [p.name for p in parts],
            "assembly_stl_mm_path": assembly.name, "part_stl_mm_paths": [p.name for p in meshes]}
    result = call_mcp_tool(MCPWorkspaceSandbox(tmp_path), _TOOL, args)
    assert not result["isError"], result
    mcp = result["structuredContent"]
    assert mcp["artifacts"][0]["path"] == mcp["output_step_path"]
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        response = client.post(_ROUTE, json=args)
        assert response.status_code == 200, response.text
        web = response.json()
        artifact, = web["artifacts"]
        download = client.get(artifact["download_url"])
        assert download.status_code == 200 and download.content == step_bytes
        assert download.headers["content-type"].startswith("application/step")
    assert calls == [inputs] * 3
    for data in (cli, mcp, web):
        assert data["status"] == "partial" and data["source_import"]["review_required"]
        assert data["warnings"] == ["review placements"]


def test_incomplete_incompatible_or_outside_inputs_never_reach_reader(inputs, tmp_path, monkeypatch):
    product, parts, assembly, meshes = inputs

    def unexpected(*args, **kwargs):
        pytest.fail("invalid assembly input reached backend")

    monkeypatch.setattr(catia_assembly, "convert_catia_assembly_to_step", unexpected)
    monkeypatch.setattr(catia_assembly, "inspect_catia_assembly", unexpected)
    sandbox = MCPWorkspaceSandbox(tmp_path)
    command = ["project-3d", str(product), "--action", "read-xcaf-bom"]
    assert main(command + ["--component", str(parts[0])] * 257) == 2
    assert main(command + ["--part-stl-mm", str(meshes[0])]) == 2
    args = {"action": "convert_step", "model_path": product.name, "component_paths": [parts[0].name],
            "assembly_stl_mm_path": assembly.name, "part_stl_mm_paths": [meshes[0].name]}
    outside = tmp_path.parent
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        for extra, status in [
            ({"action": "project_hlr"}, 422),
            ({"action": "project_analytic_hlr"}, 422),
            ({"model_path": parts[0].name}, 422),
            ({"component_paths": []}, 422),
            ({"component_paths": [product.name]}, 422),
            ({"component_paths": [parts[0].name] * 257}, 422),
            ({"part_stl_mm_paths": [meshes[0].name] * 257}, 422),
            ({"part_stl_mm_paths": [parts[0].name]}, 422),
            ({"assembly_stl_mm_path": parts[0].name}, 422),
            ({"part_stl_mm_paths": [], "assembly_stl_mm_path": None}, 422),
            ({"action": "read_xcaf_bom", "part_stl_mm_paths": []}, 422),
            ({"action": "read_xcaf_bom", "assembly_stl_mm_path": None}, 422),
            ({"tool_step_path": "tool.step"}, 422),
            ({"boolean_op": "cut"}, 422),
            ({"action": "read_xcaf_bom", "component_paths": [], "part_stl_mm_paths": [],
              "assembly_stl_mm_path": None, "boolean_op": "cut"}, 422),
            ({"companion_step_path": "geometry.stp"}, 422),
            ({"reference_step_path": "check.step"}, 422),
            ({"component_paths": [str(outside / "other.CATPart")]}, 403),
            ({"part_stl_mm_paths": [str(outside / "other.stl")]}, 403),
            ({"action": "read_xcaf_bom", "assembly_stl_mm_path": str(outside / "other.stl")}, 403),
            ({"component_paths": ["missing.CATPart"]}, 404),
        ]:
            rejected = call_mcp_tool(sandbox, _TOOL, {**args, **extra})
            assert rejected["isError"], rejected
            response = client.post(_ROUTE, json={**args, **extra})
            assert response.status_code == status, response.text
            assert "download_url" not in response.text
    assert not list(sandbox.tasks_root.iterdir())
