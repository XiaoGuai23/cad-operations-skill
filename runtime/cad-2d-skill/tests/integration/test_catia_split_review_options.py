"""CATPart split-review transport checks. The stub ZIP tests no CAD geometry."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
from types import ModuleType
import zipfile

from fastapi.testclient import TestClient
import pytest

from cad_skill_core.cli import main
from cad_skill_core.mcp.http_app import WebProject3DRequest, create_mcp_http_app
from cad_skill_core.mcp.registry import ProjectExternal3DArgs, call_mcp_tool
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox


ACTION = "review_solid_and_fills"
TOOL = "cad_project_external_3d"
ROUTE = "/api/v1/tasks/project-3d"
ZIP = "review-solid-and-fills.zip"
OPTIONS = {"project_name": "核对", "drawing_number": "RC-8", "sheet_size": "A2", "scale": "1:2"}


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "part.CATPart"
    path.write_bytes(b"transport fixture")
    return path


@pytest.fixture
def review_stub(monkeypatch):
    calls = []
    stub = ModuleType("cad_skill_core.modeling3d.catia_review")

    def review(path, output_dir, **kwargs):
        calls.append((Path(path), Path(output_dir), kwargs))
        if stub.mode == "error":
            raise ValueError("No reviewable solid")
        output_dir.mkdir(parents=True, exist_ok=True)
        bundle = output_dir / ZIP
        if stub.mode == "outside":
            bundle = output_dir.parent / "unpublished.zip"
        if stub.mode == "suffix":
            bundle = bundle.with_suffix(".step")
        if stub.mode == "empty":
            bundle.touch(exist_ok=False)
        else:
            with zipfile.ZipFile(bundle, "x") as archive:
                archive.writestr("summary.json", '{"fixture":true}')
        digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
        return {
            "status": "passed" if stub.mode == "wrong_status" else "partial",
            "review_required": stub.mode != "no_review",
            "output_bundle_path": str(bundle),
            "bundle_sha256": "0" * 64 if stub.mode == "bad_hash" else digest,
            "warnings": ["Review only"], "summary": {"fixture": True},
        }

    stub.mode = "ok"
    stub.calls = calls
    stub.review_solid_and_fills = review
    monkeypatch.setitem(sys.modules, stub.__name__, stub)
    return stub


def _cli(source, output, *extra):
    return main(["project-3d", str(source), "--action", "review-solid-and-fills",
                 "--out", str(output), "--json", *extra])


def _assert_bundle(data):
    assert data["review_required"] is True and data["status"] == "partial"
    assert data["summary"] == {"fixture": True} and data["warnings"] == ["Review only"]
    path = Path(data["output_bundle_path"])
    assert path.name == ZIP
    content = path.read_bytes()
    assert hashlib.sha256(content).hexdigest() == data["bundle_sha256"]
    if "task_id" in data:
        assert path.parent.name == "output" and path.parent.parent.name == data["task_id"]
        artifact, = data["artifacts"]
        assert artifact["sha256"] == data["bundle_sha256"] and artifact["size"] == len(content)
        assert artifact["name"] == ZIP and Path(artifact["path"]) == path
    return content


def test_cli_mcp_http_same_options_and_verified_download(source, review_stub, capsys):
    root = source.parent
    assert _cli(source, root / "cli", "--title", "核对", "--drawing-number", "RC-8",
                "--sheet-size", "A2", "--scale", "1:2", "--views", "front", "top", "left") == 0
    cli = json.loads(capsys.readouterr().out)
    assert cli["action"] == "review-solid-and-fills"
    _assert_bundle(cli)
    result = call_mcp_tool(MCPWorkspaceSandbox(root), TOOL, {"model_path": source.name, "action": ACTION, **OPTIONS})
    assert not result["isError"], result
    mcp = result["structuredContent"]
    _assert_bundle(mcp)
    with TestClient(create_mcp_http_app(root, retention_days=0)) as client:
        response = client.post(ROUTE, json={"input_3d_path": source.name, "action": ACTION, **OPTIONS})
        assert response.status_code == 200, response.text
        web = response.json()
        assert web["action"] == mcp["action"] == ACTION and web["task_id"] != mcp["task_id"]
        for task in (mcp, web):
            data = client.get("/api/v1/tasks/" + task["task_id"]).json()
            url = data["artifacts"][0]["download_url"]
            download = client.get(url)
            assert download.status_code == 200 and download.content == _assert_bundle(task)
            assert download.headers["content-type"] == "application/zip"
            assert client.get(url.rsplit("/", 1)[0] + "/task-meta.json").status_code == 404
        assert web["artifacts"][0]["download_url"] == url
        bundle = Path(web["output_bundle_path"])
        bundle.write_bytes(b"modified fixture")
        assert client.get(url).status_code == 409
    with TestClient(create_mcp_http_app(root, allowed_tools=["cad_doctor"], retention_days=0)) as restricted:
        assert restricted.get(url).status_code == 403
        assert restricted.get(url.replace(web["task_id"], web["task_id"].upper())).status_code == 403
    assert len(review_stub.calls) == 3
    assert all(path == source and kwargs == OPTIONS for path, _, kwargs in review_stub.calls)
    assert source.read_bytes() == b"transport fixture"


def test_default_values_and_schema_parity(source, review_stub, monkeypatch):
    from cad_skill_core.mcp.schema_parity import audit_surface_schema_parity

    monkeypatch.setenv("CAD_MCP_WORKSPACE", str(source.parent))
    report = audit_surface_schema_parity()
    assert report["passed"] and report["tool_count"] == 42, report["issues"]
    assert report["full_schema_chars"] < 57000 and report["compact_schema_chars"] < 11500
    for model in (ProjectExternal3DArgs, WebProject3DRequest):
        assert model(model_path=source.name).action == "project_hlr"
    assert _cli(source, source.parent / "cli") == 0
    with TestClient(create_mcp_http_app(source.parent, retention_days=0)) as client:
        assert client.post(ROUTE, json={"model_path": source.name, "action": ACTION}).status_code == 200
    assert len(review_stub.calls) == 2
    assert all(options == {"project_name": None, "drawing_number": "HLR-3D-01", "sheet_size": "A3", "scale": "auto"}
               for _, _, options in review_stub.calls)


def test_cli_leaves_directory_resolution_to_the_checked_publisher(source, review_stub, monkeypatch):
    requested = source.parent / "component" / ".." / "cli"
    original = review_stub.review_solid_and_fills

    def checked(path, output_dir, **kwargs):
        assert output_dir == requested
        return original(path, output_dir.resolve(), **kwargs)

    monkeypatch.setattr(review_stub, "review_solid_and_fills", checked)
    assert _cli(source, requested) == 0


def test_missing_output_conflicting_inputs_and_outside_paths_do_not_start_review(source, review_stub):
    root = source.parent
    assert main(["project-3d", str(source), "--action", "review-solid-and-fills", "--json"]) == 2
    args = {"model_path": "../outside.CATPart", "action": ACTION}
    assert call_mcp_tool(MCPWorkspaceSandbox(root), TOOL, args)["isError"]
    with TestClient(create_mcp_http_app(root, retention_days=0)) as client:
        assert client.post(ROUTE, json=args).status_code == 403
        conflict = {"model_path": source.name, "input_3d_path": "other.CATPart", "action": ACTION}
        assert client.post(ROUTE, json=conflict).status_code == 422
    assert not review_stub.calls and not list((root / "tasks").iterdir())


@pytest.mark.parametrize(("override", "extra"), [
    ({"model_path": "part.step"}, ()),
    ({"model_path": "part.CATProduct"}, ()),
    ({"model_path": "part.stl"}, ()),
    ({"companion_step_path": "ref.step"}, ("--companion-step", "ref.step")),
    ({"reference_step_path": "ref.step"}, ("--reference-step", "ref.step")),
    ({"include_planar_fills": True}, ("--include-planar-fills",)),
    ({"review_shaft_diameter": True}, ("--review-shaft-diameter",)),
    ({"component_paths": ["a.CATPart"]}, ("--component", "a.CATPart")),
    ({"assembly_stl_mm_path": "assembly.stl"}, ("--assembly-stl-mm", "assembly.stl")),
    ({"part_stl_mm_paths": ["a.stl"]}, ("--part-stl-mm", "a.stl")),
    ({"section_mode": "half"}, ("--section", "half")),
    ({"y_plane": 0.0}, ("--y-plane", "0")),
    ({"views": ["front"]}, ("--views", "front")),
    ({"views": ["top", "front", "left"]}, ("--views", "top", "front", "left")),
    ({"tool_step_path": "tool.step"}, None),
    ({"boolean_op": "cut"}, None),
])
def test_incompatible_options_never_start_review(source, review_stub, override, extra):
    root = source.parent
    args = {"model_path": source.name, "action": ACTION, **override}
    model = root / args["model_path"]
    if model != source:
        model.write_bytes(b"wrong format")
    if extra is not None:
        assert _cli(model, root / "cli", *extra) == 2
        assert not (root / "cli").exists()
    assert call_mcp_tool(MCPWorkspaceSandbox(root), TOOL, args)["isError"]
    with TestClient(create_mcp_http_app(root, retention_days=0)) as client:
        assert client.post(ROUTE, json=args).status_code == 422
    assert not review_stub.calls and not list((root / "tasks").iterdir())


@pytest.mark.parametrize("policy", [{"read_only": True}, {"allowed_tools": ["cad_doctor"]}, {"domains": ["civil"]}])
def test_review_enforces_creation_policy(source, review_stub, policy):
    root = source.parent
    args = {"model_path": source.name, "action": ACTION}
    assert call_mcp_tool(MCPWorkspaceSandbox(root, **policy), TOOL, args)["isError"]
    with TestClient(create_mcp_http_app(root, retention_days=0, **policy)) as client:
        assert client.post(ROUTE, json=args).status_code == 403
    assert not review_stub.calls and not list(root.rglob("*.zip"))


@pytest.mark.parametrize("mode", ["error", "outside", "suffix", "empty", "bad_hash", "wrong_status", "no_review"])
def test_invalid_review_result_has_no_published_artifact(source, review_stub, mode):
    review_stub.mode = mode
    root = source.parent
    assert _cli(source, root / "cli") == 2
    args = {"model_path": source.name, "action": ACTION}
    res = call_mcp_tool(MCPWorkspaceSandbox(root), TOOL, args)
    assert res["isError"] and "artifacts" not in res["structuredContent"]
    with TestClient(create_mcp_http_app(root, retention_days=0)) as client:
        response = client.post(ROUTE, json=args)
        assert response.status_code == 422 and "artifacts" not in response.json()
        for _, output, _ in review_stub.calls[1:]:
            assert not (output.parent / "task-meta.json").exists()
            assert client.get(f"/api/v1/tasks/{output.parent.name}/artifacts/{ZIP}").status_code == 404
    assert source.read_bytes() == b"transport fixture"
