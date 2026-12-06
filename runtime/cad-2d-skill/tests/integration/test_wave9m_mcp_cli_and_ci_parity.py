"""Step 9M integration suite: MCP & CLI wiring across all 5 Wave 9 Pillars + Headless CI Parity Gate."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

import ezdxf
import pytest

from cad_skill_core.cad_drivers.delivery_evidence import (
    build_merkle_delivery_manifest,
    verify_merkle_delivery_manifest,
)
from cad_skill_core.cli import main as cli_main
from cad_skill_core.inspection.brep_dfm import analyze_brep_dfm
from cad_skill_core.mcp.registry import call_mcp_tool, list_mcp_tools
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox
from cad_skill_core.modeling3d.exporters import export_assembly_step, transform_solid_mesh
from cad_skill_core.modeling3d.hlr_projector import project_step_analytic_views
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D
from cad_skill_core.modeling3d.step_xcaf import read_step_xcaf_assembly
from cad_skill_core.standards.enterprise_pack import create_enterprise_pack


def _make_sample_step(step_path: Path) -> Path:
    b1 = build_solid_mesh(Box3D(kind="box", width=60.0, depth=40.0, height=20.0, source_id="base_plate"))
    b2 = transform_solid_mesh(
        build_solid_mesh(Box3D(kind="box", width=20.0, depth=20.0, height=20.0, source_id="boss")),
        translate=(80.0, 0.0, 0.0),
    )
    export_assembly_step(
        [("底板_Base", b1), ("凸台_Boss", b2)],
        step_path,
    )
    return step_path


def test_step9m_mcp_schema_budget_and_cross_pillar_dispatch(tmp_path: Path) -> None:
    sb = MCPWorkspaceSandbox(tmp_path / "ws", tool_discovery_mode="full")
    sb_comp = MCPWorkspaceSandbox(tmp_path / "ws_comp", tool_discovery_mode="compact")

    full_tools = list_mcp_tools(sandbox=sb)
    comp_tools = list_mcp_tools(sandbox=sb_comp)
    assert len(full_tools) == 42
    assert len(comp_tools) == 6
    assert len(json.dumps(full_tools, ensure_ascii=False)) < 57000
    assert len(json.dumps(comp_tools, ensure_ascii=False)) < 11500

    step_file = _make_sample_step(sb.workspace_root / "sample_assy.step")

    # 1) Pillar 2 & 3: B-Rep DFM, Remediation, 6-DOF Mate Cert v2, XCAF BOM, Analytic HLR, Enterprise Pack
    dfm_res = call_mcp_tool(
        sb,
        "cad_tolerance_and_dfm",
        {"mode": "brep_dfm", "step_path": "sample_assy.step", "spec_dict": {"min_wall_mm": 2.0}},
    )
    assert dfm_res["isError"] is False
    assert dfm_res["structuredContent"]["result"]["schema_version"] == "cad-brep-dfm-report/v1"

    thin_dxf = sb.workspace_root / "thin_plate.dxf"
    doc_thin = ezdxf.new("R2010")
    doc_thin.units = 4
    msp_t = doc_thin.modelspace()
    msp_t.add_lwpolyline([(0, 0), (80, 0), (80, 40), (0, 40)], close=True, dxfattribs={"layer": "OUTLINE"})
    msp_t.add_circle((40, 2.2), radius=1.5, dxfattribs={"layer": "OUTLINE"})
    doc_thin.saveas(thin_dxf)

    dfm_2d = call_mcp_tool(sb, "cad_tolerance_and_dfm", {"mode": "dfm_audit", "dxf_path": "thin_plate.dxf"})
    patches_2d = dfm_2d["structuredContent"]["result"].get("remediation_patches") or []
    rem_res = call_mcp_tool(
        sb,
        "cad_tolerance_and_dfm",
        {"mode": "apply_remediation", "dxf_path": "thin_plate.dxf", "spec_dict": {"patches": patches_2d}},
    )
    assert rem_res["isError"] is False

    xcaf_res = call_mcp_tool(
        sb,
        "cad_project_external_3d",
        {"model_path": "sample_assy.step", "action": "read_xcaf_bom"},
    )
    assert xcaf_res["isError"] is False
    assert xcaf_res["structuredContent"]["schema_version"] == "cad-xcaf-bom/v1"
    assert xcaf_res["structuredContent"]["total_leaf_instances"] >= 2

    an_hlr = call_mcp_tool(
        sb,
        "cad_project_external_3d",
        {"model_path": "sample_assy.step", "action": "project_analytic_hlr", "section_mode": "full"},
    )
    assert an_hlr["isError"] is False
    assert any(a["name"] == "analytic_views.dxf" for a in an_hlr["structuredContent"]["artifacts"])

    pack_zip = sb.workspace_root / "inst.cad-pack.zip"
    create_enterprise_pack(pack_zip, pack_id="inst-v1", organization_name="测试设计院", org_code="TST")
    mech_res = call_mcp_tool(
        sb,
        "cad_generate_mechanical_2d",
        {
            "markdown_brief": "法兰盘，外径 120，内孔 50，厚度 18，节圆直径 88，螺栓孔数 4，螺栓孔径 12",
            "enterprise_pack_path": "inst.cad-pack.zip",
        },
    )
    assert mech_res["isError"] is False
    assert mech_res["structuredContent"]["enterprise_compliance_report"]["post_hoc_repairs"] == 0

    # 2) Pillar 4 & 5: Electrical auto-sized SLD + TCC plot, WWTP LP inverts + Storm optimizer, Bridge opt, Acceptance Visual+Merkle
    tcc_plot = call_mcp_tool(
        sb,
        "cad_electrical_analysis",
        {
            "mode": "tcc_plot",
            "spec": {
                "cti_s": 0.30,
                "max_fault_current_ka": 16.0,
                "min_fault_current_ka": 4.5,
                "relays": [
                    {"id": "R1", "name": "10kV出线", "curve": "SI", "pickup_current_a": 600.0, "tms": 0.10},
                    {"id": "R2", "name": "10kV进线", "curve": "SI", "pickup_current_a": 1800.0, "tms": 0.38},
                ],
            },
        },
    )
    assert tcc_plot["isError"] is False
    assert len(tcc_plot["structuredContent"]["artifacts"]) == 2

    sld_fault = call_mcp_tool(
        sb,
        "cad_generate_electrical_sld",
        {
            "auto_size_from_fault": True,
            "spec": {
                "title": "110/10kV 变电站",
                "voltage_levels": [
                    {"name": "110kV", "bus": "单母分段", "feeders": 2, "transformers": 2},
                    {"name": "10kV", "bus": "单母分段", "feeders": 4},
                ],
            },
        },
    )
    assert sld_fault["isError"] is False
    assert sld_fault["structuredContent"]["status"] == "passed"

    lp_inv = call_mcp_tool(
        sb,
        "cad_generate_wwtp",
        {
            "mode": "lp_inverts",
            "spec": {
                "ground_elevation_m": 5.0,
                "pipes": [
                    {
                        "id": "G1",
                        "system": "污水支管",
                        "dn_mm": 400,
                        "x1_m": 10.0,
                        "y1_m": 20.0,
                        "z1_invert_m": 2.0,
                        "x2_m": 50.0,
                        "y2_m": 20.0,
                        "z2_invert_m": 1.6,
                    },
                    {
                        "id": "G2",
                        "system": "污水干管",
                        "dn_mm": 500,
                        "x1_m": 50.0,
                        "y1_m": 20.0,
                        "z1_invert_m": 1.4,
                        "x2_m": 100.0,
                        "y2_m": 20.0,
                        "z2_invert_m": 0.9,
                    },
                ],
            },
        },
    )
    assert lp_inv["isError"] is False
    assert lp_inv["structuredContent"]["status"] == "passed"

    st_opt = call_mcp_tool(sb, "cad_generate_wwtp", {"mode": "optimize_storm", "spec": {}})
    assert st_opt["isError"] is False
    assert st_opt["structuredContent"]["status"] == "passed"

    br_opt = call_mcp_tool(
        sb,
        "cad_civil_bridge_calc",
        {"mode": "optimize_design", "params": {"span_m": 30.0, "n_spans": 3, "deck_width_m": 12.0}},
    )
    assert br_opt["isError"] is False
    assert br_opt["structuredContent"]["result"]["status"] == "passed"

    # Visual containment gate + Redline diagnostic overlay + Merkle manifest in Unified Acceptance
    overflow_dxf = sb.workspace_root / "overflow_bad.dxf"
    d_bad = ezdxf.new("R2010")
    d_bad.units = 4
    mb = d_bad.modelspace()
    mb.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True, dxfattribs={"layer": "FRAME"})
    mb.add_lwpolyline([(25, 10), (410, 10), (410, 287), (25, 287)], close=True, dxfattribs={"layer": "FRAME"})
    mb.add_line((300, 200), (460, 200), dxfattribs={"layer": "OUTLINE"})  # deliberate border overflow
    d_bad.saveas(overflow_dxf)

    acc_res = call_mcp_tool(
        sb,
        "cad_run_acceptance",
        {
            "dxf_path": "overflow_bad.dxf",
            "visual_gate": True,
            "emit_redline_diag": True,
            "merkle_manifest": True,
        },
    )
    sc_acc = acc_res["structuredContent"]
    assert sc_acc["checks_by_id"]["visual_containment_gate"]["status"] == "failed"
    art_names = {a["name"]: Path(a["path"]) for a in sc_acc["artifacts"]}
    assert "redline-diagnostic.dxf" in art_names and art_names["redline-diagnostic.dxf"].is_file()
    assert "redline-diagnostic.png" in art_names and art_names["redline-diagnostic.png"].is_file()
    merkle_info = sc_acc["merkle_manifest"]
    assert merkle_info["schema_version"] == "cad-merkle-delivery-manifest/v2"
    ver_m = verify_merkle_delivery_manifest(merkle_info, base_dir=merkle_info["base_dir"])
    assert ver_m["verified"] is True
    assert verify_merkle_delivery_manifest(Path(merkle_info["manifest_path"]))["verified"] is True

    # P&ID netlist hook on cad_get_drawing_process
    proc_res = call_mcp_tool(
        sb,
        "cad_get_drawing_process",
        {"dxf_path": "overflow_bad.dxf", "verify_pid_netlist": True},
    )
    assert proc_res["isError"] is False
    assert proc_res["structuredContent"]["pid_netlist"]["schema_version"] == "cad-pid-netlist/v1"


def test_step9m_cli_entrypoints_and_headless_ci_fallbacks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    step_p = _make_sample_step(tmp_path / "cli_part.step")

    # 1) CLI subcommands across Wave 9 modes
    rc1 = cli_main(["tolerance-dfm", "--mode", "brep-dfm", "--step", str(step_p), "--json"])
    out1 = json.loads(capsys.readouterr().out)
    assert rc1 == 0
    assert out1["schema_version"] == "cad-brep-dfm-report/v1"

    rc2 = cli_main(["project-3d", str(step_p), "--action", "read-xcaf-bom", "--json"])
    out2 = json.loads(capsys.readouterr().out)
    assert rc2 == 0
    assert out2["schema_version"] == "cad-xcaf-bom/v1"

    rc3 = cli_main(["bridge-calc", "--mode", "optimize-design", "--json"])
    out3 = json.loads(capsys.readouterr().out)
    assert rc3 == 0
    assert out3["result"]["status"] == "passed"

    rc4 = cli_main(["generate-wwtp", "--mode", "optimize-storm", "--json"])
    out4 = json.loads(capsys.readouterr().out)
    assert rc4 == 0
    assert out4["status"] == "passed"

    # 2) Headless CI Parity Gate: mock OCP unavailable AND dxf2dwg unavailable simultaneously
    monkeypatch.setitem(sys.modules, "OCP", None)
    monkeypatch.setattr(
        "cad_skill_core.cad_drivers.native_ops.probe_dwg_converter_status",
        lambda *_a, **_kw: {"ready": False, "import_ready": False, "export_ready": False},
    )

    rep_fallback = analyze_brep_dfm(step_p)
    assert rep_fallback["schema_version"] == "cad-brep-dfm-report/v1"
    assert rep_fallback["ocp_available"] is False
    assert rep_fallback["engine"] == "mesh_fallback"

    xcaf_fallback = read_step_xcaf_assembly(step_p)
    assert xcaf_fallback["schema_version"] == "cad-xcaf-bom/v1"
    assert xcaf_fallback["total_leaf_instances"] >= 2

    hlr_dxf = tmp_path / "fallback_hlr.dxf"
    hlr_fallback = project_step_analytic_views(step_p, output_dxf_path=hlr_dxf)
    assert hlr_dxf.is_file()
    assert hlr_fallback["status"] != "failed"

    manifest = build_merkle_delivery_manifest(
        hlr_dxf,
        audit_report={"status": "passed", "gate": "ci_headless"},
        base_dir=tmp_path,
        output_manifest_path=tmp_path / "merkle.json",
    )
    assert manifest["leaves"]["dwg_structure_leaf"]["status"] == "converter_unavailable"
    verified = verify_merkle_delivery_manifest(tmp_path / "merkle.json")
    assert verified["verified"] is True
    assert verified["tampered_leaves"] == []
