"""All vector-diff entry points retain the original coordinate evidence."""
import json

import ezdxf
from fastapi.testclient import TestClient
import pytest

from cad_skill_core.cli import main
from cad_skill_core.mcp import create_mcp_http_app, registry
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox
from cad_skill_core.rendering.vector_scene import compute_dxf_vector_diff
from cad_skill_core.revision.common import sha256_file


@pytest.fixture
def pair(tmp_path):
    before, after = tmp_path / "旧图.dxf", tmp_path / "新图.dxf"
    doc = ezdxf.new("R2018", units=4)
    circles = [
        doc.modelspace().add_circle(center, index + 2)
        for index, center in enumerate(((12, 14), (70, 10), (25, 60), (80, 55), (50, 35), (33, 30)))
    ]
    doc.saveas(before)
    for c in circles:
        c.translate(147, 253, 0)
    circles[-1].translate(3, 0, 0)
    doc.saveas(after)
    return before, after


@pytest.mark.parametrize("register", [False, True])
def test_registration_is_optional_and_consistent(pair, tmp_path, capsys, register):
    a, b = pair
    hashes = [sha256_file(p) for p in pair]
    expected = compute_dxf_vector_diff(a, b, include_registration=register)
    expected = json.loads(json.dumps(expected, allow_nan=False))
    assert expected["summary"]["modified"] == 6
    assert ("registration_evidence" in expected) is register
    if register:
        assert expected["registration_evidence"]["status"] == "estimated"
        assert expected["registration_evidence"]["residual_count"] == 1
    flags = ["--include-registration"] if register else []
    assert main(["vector-diff", str(a), str(b), "--json", *flags]) == 0
    cli = json.loads(capsys.readouterr().out)
    assert cli.pop("command") == "vector-diff"
    assert cli == expected
    params = {"before_dxf_path": str(a), "after_dxf_path": str(b)}
    if register:
        params["include_registration"] = True
    sandbox = MCPWorkspaceSandbox(tmp_path)
    result = registry.call_mcp_tool(sandbox, "cad_vector_diff", params, include_ui_views=False)
    assert not result["isError"]
    assert json.loads(json.dumps(result["structuredContent"])) == expected
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        response = client.post("/api/v1/tasks/vector-diff", json=params)
        assert response.status_code == 200
        assert response.json() == expected
    assert hashes == [sha256_file(p) for p in pair]


@pytest.mark.parametrize("tol", ["0", "-1", "1.1", "nan", "inf"])
def test_bad_tolerance_does_not_produce_a_comparison(pair, capsys, tol):
    assert main(["vector-diff", *map(str, pair), "--tolerance", tol, "--json"]) == 2
    captured = capsys.readouterr()
    assert "tolerance" in captured.err + captured.out


def test_numeric_strings_stay_compatible_but_booleans_are_not_lengths(pair, tmp_path):
    params = {"before_dxf_path": str(pair[0]), "after_dxf_path": str(pair[1])}
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        response = client.post("/api/v1/tasks/vector-diff", json=dict(params, tolerance="0.02"))
        assert response.status_code == 200
        assert client.post("/api/v1/tasks/vector-diff", json=dict(params, tolerance=True)).status_code >= 400
    sandbox = MCPWorkspaceSandbox(tmp_path)
    assert registry.call_mcp_tool(sandbox, "cad_vector_diff", dict(params, tolerance=True))["isError"]


def test_untrusted_tool_list_consumer_cannot_change_future_schemas():
    def schema():
        return next(t for t in registry.list_mcp_tools() if t["name"] == "cad_vector_diff")["inputSchema"]

    original = schema()
    original["properties"].clear()
    original["required"].append("extra")
    new = schema()
    assert new["required"] == ["before_dxf_path", "after_dxf_path"]
    assert set(new["properties"]) == {"before_dxf_path", "after_dxf_path", "tolerance", "include_registration"}
