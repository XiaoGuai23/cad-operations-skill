"""Wave 11M integration suite: 20-tool field-level & all-field enum parity across MCP <-> HTTP <-> CLI."""

from __future__ import annotations

from pathlib import Path

import ezdxf
from fastapi.testclient import TestClient
import pytest

from cad_skill_core.mcp.http_app import WebProject3DRequest, create_mcp_http_app
from cad_skill_core.mcp.registry import TOOL_BY_NAME
from cad_skill_core.mcp.schema_parity import (
    SURFACE_BINDINGS,
    audit_surface_schema_parity,
    compile_canonical_surface_manifest,
)
from cad_skill_core.modeling3d.exporters import export_assembly_step
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D


def test_wave11m_20_surface_field_and_enum_parity_zero_drift() -> None:
    """Verify all 20 bound MCP <-> HTTP surfaces have zero missing MCP parameters and zero field enum drift."""
    report = audit_surface_schema_parity()
    assert report["passed"] is True, f"Surface schema parity failed: {report['issues']}"
    assert report["issue_count"] == 0
    assert report["tool_count"] == 42
    assert report["full_schema_chars"] < 57_000
    assert report["compact_schema_chars"] < 11_500

    manifest = compile_canonical_surface_manifest()
    assert len(manifest["surface_bindings"]) == 20

    for sb_spec in SURFACE_BINDINGS:
        mcp_fields = set(TOOL_BY_NAME[sb_spec.mcp_tool].input_model.model_fields.keys())
        http_fields = set(sb_spec.http_model.model_fields.keys())
        missing = sorted(mcp_fields - http_fields)
        assert missing == [], f"{sb_spec.mcp_tool} -> {sb_spec.http_model.__name__} missing MCP params: {missing}"


def test_wave11m_http_project3d_model_path_boolean_scale_and_fixture_image_parity(tmp_path: Path) -> None:
    """Verify HTTP `/api/v1/tasks/project-3d` accepts MCP canonical `model_path` + `tool_step_path` + `boolean_op` + `scale`,
    legacy `input_3d_path` remains supported, and `/api/v1/fixture/propagate-change` + `/api/v1/tasks/inventory` accept full MCP params.
    """
    ws = tmp_path / "ws"
    ws.mkdir()

    # Validate model_path and input_3d_path mutual fallback + empty rejection
    with pytest.raises(ValueError):
        WebProject3DRequest()
    req_m = WebProject3DRequest(model_path="part.step", boolean_op="cut", scale="1:2")
    assert req_m.model_path == "part.step"
    assert req_m.input_3d_path == "part.step"
    req_i = WebProject3DRequest(input_3d_path="legacy.step")
    assert req_i.model_path == "legacy.step"

    # Build a valid STEP assembly for HTTP `model_path` XCAF/analytic HLR calls
    base_mesh = build_solid_mesh(Box3D(kind="box", width=40.0, depth=30.0, height=15.0, source_id="block"))
    step_path = ws / "block.step"
    export_assembly_step([("Block", base_mesh)], step_path)

    app = create_mcp_http_app(ws)
    client = TestClient(app)

    r_bom = client.post(
        "/api/v1/tasks/project-3d",
        json={
            "model_path": str(step_path),
            "action": "read_xcaf_bom",
            "boolean_op": "cut",
            "scale": "auto",
            "views": ["front", "top", "left", "right"],
        },
    )
    assert r_bom.status_code == 200, r_bom.text
    assert r_bom.json()["action"] == "read_xcaf_bom"

    r_hlr = client.post(
        "/api/v1/tasks/project-3d",
        json={
            "model_path": str(step_path),
            "action": "project_hlr",
            "scale": "1:1",
            "views": ["front", "left"],
        },
    )
    assert r_hlr.status_code == 200, r_hlr.text
    assert r_hlr.json().get("task_id")

    # Verify HTTP `/api/v1/tasks/inventory` accepts full MCP pagination & filter parameters
    dxf_p = ws / "inv.dxf"
    doc = ezdxf.new("R2018")
    doc.layers.add("OUTLINE", color=7)
    doc.layers.add("HOLES", color=3)
    msp = doc.modelspace()
    msp.add_line((0, 0), (100, 0), dxfattribs={"layer": "OUTLINE"})
    msp.add_circle((50, 25), 6.0, dxfattribs={"layer": "HOLES"})
    doc.saveas(dxf_p)

    r_inv = client.post(
        "/api/v1/tasks/inventory",
        json={
            "dxf_path": str(dxf_p),
            "layers": ["HOLES"],
            "entity_types": ["CIRCLE"],
            "region_box": [0.0, 0.0, 100.0, 60.0],
            "include_vertices": False,
            "limit": 5,
            "cursor": 0,
        },
    )
    assert r_inv.status_code == 200, r_inv.text

    # Verify HTTP `/api/v1/fixture/propagate-change` accepts `include_image_base64` without 422 extra_forbidden
    r_fix = client.post(
        "/api/v1/fixture/propagate-change",
        json={
            "mode": "propagate",
            "assembly_family": "drilling_jig",
            "include_image_base64": False,
        },
    )
    assert r_fix.status_code == 200, r_fix.text
