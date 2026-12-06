"""Step 10M Integration Suite — Sandbox Escape Closure, Read/Write Security Separation,
Offline Merkle v2 Acceptance Verification, Native 'left' Analytic HLR, and Single-Source
MCP <-> HTTP <-> CLI Schema Parity (`cad-surface-schema-manifest/v1`).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import ezdxf
from fastapi.testclient import TestClient
import pytest

from cad_skill_core.cad_drivers.delivery_evidence import verify_merkle_delivery_manifest
from cad_skill_core.cli import main as cli_main
from cad_skill_core.mcp.http_app import create_mcp_http_app
from cad_skill_core.mcp.registry import READ_ONLY_SAFE_TOOLS, TOOL_BY_NAME, call_mcp_tool, list_mcp_tools
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox
from cad_skill_core.mcp.schema_parity import (
    SURFACE_SCHEMA_MANIFEST_VERSION,
    audit_surface_schema_parity,
    compile_canonical_surface_manifest,
)
from cad_skill_core.modeling3d.exporters import export_assembly_step, transform_solid_mesh
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D


def _make_plate_dxf(path: Path, *, secret_text: str | None = None) -> tuple[Path, str]:
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (60, 0), (60, 40), (0, 40)], close=True, dxfattribs={"layer": "OUTLINE"})
    hole = msp.add_circle((5.5, 20.0), 5.0, dxfattribs={"layer": "OUTLINE"})
    if secret_text:
        msp.add_text(secret_text, dxfattribs={"insert": (15, 20), "height": 3.0})
    doc.saveas(path)
    return path, str(hole.dxf.handle)


def _make_asymmetric_step(path: Path) -> Path:
    b1 = build_solid_mesh(Box3D(kind="box", width=60.0, depth=40.0, height=20.0, source_id="base"))
    b2 = transform_solid_mesh(
        build_solid_mesh(Box3D(kind="box", width=16.0, depth=16.0, height=12.0, source_id="boss")),
        translate=(-15.0, 0.0, 26.0),
    )
    export_assembly_step([("Base", b1), ("Boss", b2)], path)
    return path


def test_step10m_sandbox_escape_closed_on_apply_remediation_and_brep_dfm(tmp_path: Path) -> None:
    """[P0] 9M-P0-SANDBOX-ESCAPE-APPLY-REMEDIATION: block outside-sandbox `spec_dict['target']` & symlinks."""
    ws = tmp_path / "sandbox_ws"
    outside = tmp_path / "outside_host"
    ws.mkdir(parents=True)
    outside.mkdir(parents=True)

    sec_dxf, sec_handle = _make_plate_dxf(outside / "confidential_plate.dxf", secret_text="TOP SECRET SALARY DATA")
    sb = MCPWorkspaceSandbox(ws)

    # 1) Outside-sandbox path in spec_dict['target'] MUST fail with MCPSandboxError and leak zero files
    res_escape = call_mcp_tool(
        sb,
        "cad_tolerance_and_dfm",
        {
            "mode": "apply_remediation",
            "spec_dict": {
                "target": str(sec_dxf),
                "patches": [
                    {
                        "target_handle": sec_handle,
                        "patch_type": "shift_hole_center",
                        "suggested_center_shift_mm": [2.0, 0.0],
                    }
                ],
            },
        },
    )
    assert res_escape["isError"] is True
    assert res_escape["structuredContent"]["error_type"] == "MCPSandboxError"
    assert "sandbox" in res_escape["structuredContent"]["error"].lower()
    assert list(ws.rglob("*.dxf")) == []

    # 2) Symlink inside workspace pointing outside MUST also fail with MCPSandboxError
    sym_dxf = ws / "evil_link.dxf"
    try:
        sym_dxf.symlink_to(sec_dxf)
        symlink_created = True
    except OSError:
        symlink_created = False
    if symlink_created:
        res_sym = call_mcp_tool(
            sb,
            "cad_tolerance_and_dfm",
            {"mode": "apply_remediation", "spec_dict": {"target": str(sym_dxf), "patches": []}},
        )
        assert res_sym["isError"] is True
        assert res_sym["structuredContent"]["error_type"] == "MCPSandboxError"

    # 3) Outside-sandbox path smuggled inside brep_dfm spec_dict['target'] MUST also fail closed
    outside_step = _make_asymmetric_step(outside / "secret_model.step")
    res_brep_escape = call_mcp_tool(
        sb,
        "cad_tolerance_and_dfm",
        {"mode": "brep_dfm", "spec_dict": {"target": str(outside_step)}},
    )
    assert res_brep_escape["isError"] is True
    assert res_brep_escape["structuredContent"]["error_type"] == "MCPSandboxError"

    # 4) Legitimate in-sandbox DXF remediation via both `dxf_path` and `spec_dict['target']` succeeds cleanly
    in_dxf, in_handle = _make_plate_dxf(ws / "in_sandbox.dxf")
    for payload in (
        {
            "mode": "apply_remediation",
            "dxf_path": "in_sandbox.dxf",
            "spec_dict": {
                "patches": [
                    {
                        "target_handle": in_handle,
                        "patch_type": "shift_hole_center",
                        "suggested_center_shift_mm": [2.0, 0.0],
                    }
                ]
            },
        },
        {
            "mode": "apply_remediation",
            "spec_dict": {"target": "in_sandbox.dxf", "patches": []},
        },
    ):
        ok_res = call_mcp_tool(sb, "cad_tolerance_and_dfm", payload)
        assert ok_res["isError"] is False, ok_res
        rem_out = ok_res["structuredContent"]["result"]
        assert rem_out["task_id"].startswith("dfmrem-")
        assert len(rem_out["artifacts"]) == 1
        assert Path(rem_out["artifacts"][0]["path"]).is_file()


def test_step10m_readonly_security_separation_and_surface_schema_parity(tmp_path: Path) -> None:
    """[P1 + Innovation #1] Verify read/write separation + zero MCP <-> HTTP <-> CLI schema drift."""
    # 1) Audit single-source schema parity & token budgets
    parity = audit_surface_schema_parity()
    assert parity["passed"] is True, parity["issues"]
    assert parity["schema_version"] == SURFACE_SCHEMA_MANIFEST_VERSION
    assert parity["tool_count"] == 42
    assert parity["full_schema_chars"] < 57_000
    assert parity["compact_tool_count"] == 6
    assert parity["compact_schema_chars"] < 11_500

    manifest = compile_canonical_surface_manifest()
    assert len(manifest["surface_bindings"]) >= 10

    # 2) Verify READ_ONLY_SAFE_TOOLS & readOnlyHint exclude mutating-capable tools
    assert "cad_tolerance_and_dfm" not in READ_ONLY_SAFE_TOOLS
    assert "cad_civil_bridge_calc" not in READ_ONLY_SAFE_TOOLS
    assert TOOL_BY_NAME["cad_tolerance_and_dfm"].annotations["readOnlyHint"] is False
    assert TOOL_BY_NAME["cad_civil_bridge_calc"].annotations["readOnlyHint"] is False

    ro_sb = MCPWorkspaceSandbox(tmp_path / "ro_ws", read_only=True)
    ro_names = {t["name"] for t in list_mcp_tools(sandbox=ro_sb)}
    assert "cad_tolerance_and_dfm" not in ro_names
    assert "cad_civil_bridge_calc" not in ro_names

    for tool_n, args_n in (
        ("cad_tolerance_and_dfm", {"mode": "apply_remediation", "spec_dict": {"patches": []}}),
        ("cad_civil_bridge_calc", {"mode": "thesis_docx", "params": {}}),
        ("cad_civil_bridge_calc", {"mode": "retaining_wall_section", "params": {}}),
    ):
        denied = call_mcp_tool(ro_sb, tool_n, args_n)
        assert denied["isError"] is True
        assert "READ_ONLY" in denied["structuredContent"]["error"]


def test_step10m_offline_merkle_v2_acceptance_and_native_left_analytic_hlr(
    tmp_path: Path, capsys: Any
) -> None:
    """[P1] Verify zero-arg offline `verify_merkle_delivery_manifest(manifest_path)` and native 'left' HLR."""
    ws = tmp_path / "acc_ws"
    ext_root = tmp_path / "deep" / "external" / "a" / "b" / "c" / "d"
    (ws / "tasks" / "t1" / "output").mkdir(parents=True)
    ext_root.mkdir(parents=True)

    in_ws_dxf, _ = _make_plate_dxf(ws / "tasks" / "t1" / "output" / "part_ws.dxf")
    deep_ext_dxf, _ = _make_plate_dxf(ext_root / "part_ext.dxf")

    sb = MCPWorkspaceSandbox(ws, allowed_read_roots=[ext_root])

    # 1) Both in-workspace task DXF and deep external-root DXF verify 100% offline with base_dir=None!
    for target_p in (in_ws_dxf, deep_ext_dxf):
        acc_res = call_mcp_tool(
            sb,
            "cad_run_acceptance",
            {"dxf_path": str(target_p), "tier": "light", "merkle_manifest": True},
        )
        assert acc_res["isError"] is False, acc_res
        sc = acc_res["structuredContent"]
        m_path = Path(sc["merkle_manifest_path"])
        assert m_path.is_file()
        ver_offline = verify_merkle_delivery_manifest(m_path)
        assert ver_offline["verified"] is True, ver_offline

    # 2) HTTP POST /api/v1/tasks/acceptance forwards visual_gate + merkle_manifest cleanly
    app = create_mcp_http_app(ws, allowed_read_roots=[ext_root])
    client = TestClient(app)
    r_http_acc = client.post(
        "/api/v1/tasks/acceptance",
        json={"dxf_path": str(in_ws_dxf), "tier": "light", "visual_gate": True, "merkle_manifest": True},
    )
    assert r_http_acc.status_code == 200, r_http_acc.text
    http_acc_json = r_http_acc.json()
    assert "visual_containment_gate" in http_acc_json["checks_by_id"]
    assert verify_merkle_delivery_manifest(Path(http_acc_json["merkle_manifest_path"]))["verified"] is True

    # 3) Native 'left' view in project_analytic_hlr across MCP, HTTP, and CLI (never rewritten to 'right'!)
    step_p = _make_asymmetric_step(ws / "asym.step")
    mcp_hlr = call_mcp_tool(
        sb,
        "cad_project_external_3d",
        {"model_path": "asym.step", "action": "project_analytic_hlr", "views": ["front", "left", "right"]},
    )
    assert mcp_hlr["isError"] is False, mcp_hlr
    views_dict = mcp_hlr["structuredContent"]["views"]
    assert {"front", "left", "right"} <= set(views_dict.keys())

    r_http_3d = client.post(
        "/api/v1/tasks/project-3d",
        json={"input_3d_path": "asym.step", "action": "project_analytic_hlr", "views": ["front", "left"]},
    )
    assert r_http_3d.status_code == 200, r_http_3d.text
    assert {"front", "left"} <= set(r_http_3d.json()["views"].keys())

    cli_out_dir = tmp_path / "cli_hlr_left"
    rc = cli_main(
        [
            "project-3d",
            str(step_p),
            "--action",
            "project-analytic-hlr",
            "--views",
            "front",
            "left",
            "--out",
            str(cli_out_dir),
            "--json",
        ]
    )
    cli_payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert {"front", "left"} <= set(cli_payload["views"].keys())
