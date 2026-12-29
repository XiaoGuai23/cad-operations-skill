"""End-to-end integration tests for all 6 Skill & Industry Vertical Upgrades."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import ezdxf
import pytest

from cad_skill_core.benchmark.skill_routing_eval import run_skill_routing_evaluation
from cad_skill_core.civil import (
    audit_3d_tendon_spatial_collision,
    check_bridge_seismic_e1_e2,
    compute_box_girder_section,
    compute_curved_skew_bridge_layout,
    run_full_bridge_calculation,
    solve_continuous_bridge_superstructure,
)
from cad_skill_core.electrical import (
    audit_electrical_sld,
    compute_short_circuit_and_breaker_check,
    generate_electrical_sld_bundle,
    generate_secondary_control_dxf,
    normalize_bus_topology,
)
from cad_skill_core.environmental import (
    audit_yard_piping_clashes,
    generate_valve_vault_detail_dxf,
    generate_wwtp_yard_piping_bundle,
    simulate_wwtp_dynamic_storm_routing,
)
from cad_skill_core.inspection.tolerance_and_dfm import (
    analyze_tolerance_stackup_1d,
    audit_mechanical_dfm,
    solve_iso_fit,
)
from cad_skill_core.mcp.registry import call_mcp_tool, list_mcp_tools
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox
from cad_skill_core.modeling3d.exporters import export_binary_stl
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D
from cad_skill_core.revision.redline_pdf import create_redline_pdf_from_dxf
from cad_skill_core.standards.enterprise_pack import create_enterprise_pack


def test_upgrade_1_and_2_mcp_full_alignment_domain_scoping_and_skill_eval(tmp_path: Path) -> None:
    """Verify all first-class MCP tools (42 total incl. HVAC/Tianzheng), `--domain` token trimming, and skill routing eval."""
    full_tools = list_mcp_tools()
    tool_names = [t["name"] for t in full_tools]
    assert len(full_tools) == 42
    expected_new = {
        "cad_run_acceptance",
        "cad_project_external_3d",
        "cad_grip_edit",
        "cad_generate_wwtp",
        "cad_redline_closeout",
        "cad_tolerance_and_dfm",
        "cad_manage_enterprise_pack",
        "cad_electrical_analysis",
        "cad_reconstruct_tianzheng",
        "cad_generate_hvac",
        "cad_audit_hvac",
    }
    assert expected_new <= set(tool_names)
    for t in full_tools:
        assert t["inputSchema"].get("additionalProperties") is False
        assert isinstance(t.get("title"), str) and t["title"]
        assert isinstance(t.get("annotations"), dict)

    # Domain scoping cuts tool list dramatically while keeping domain tools intact
    sb_elec = MCPWorkspaceSandbox(tmp_path / "ws_elec", domains=["electrical"])
    elec_tools = {t["name"] for t in list_mcp_tools(sandbox=sb_elec)}
    assert {"cad_doctor", "cad_generate_electrical_sld", "cad_electrical_analysis"} <= elec_tools
    assert len(elec_tools) <= 6

    sb_hvac = MCPWorkspaceSandbox(tmp_path / "ws_hvac", domains=["hvac"])
    hvac_tools = {t["name"] for t in list_mcp_tools(sandbox=sb_hvac)}
    assert {"cad_doctor", "cad_reconstruct_tianzheng", "cad_generate_hvac", "cad_audit_hvac", "cad_preview_and_diff"} <= hvac_tools
    assert len(hvac_tools) <= 8

    sb_full = MCPWorkspaceSandbox(tmp_path / "ws_full", allowed_read_roots=[tmp_path])

    # Exercise `cad_project_external_3d` + `cad_run_acceptance(driver_preference='opensource')`
    stl_file = tmp_path / "block.stl"
    mesh = build_solid_mesh(Box3D(kind="box", width=80.0, depth=50.0, height=30.0, source_id="s1"))
    export_binary_stl(mesh, stl_file)

    proj_resp = call_mcp_tool(
        sb_full,
        "cad_project_external_3d",
        {"model_path": str(stl_file), "section_mode": "full", "drawing_number": "HLR-MCP-01"},
    )
    assert proj_resp["isError"] is False
    proj_dxf = proj_resp["structuredContent"]["dxf_path"]
    assert Path(proj_dxf).is_file()

    acc_resp = call_mcp_tool(
        sb_full,
        "cad_run_acceptance",
        {"dxf_path": proj_dxf, "tier": "delivery", "driver_preference": "opensource"},
    )
    report = acc_resp["structuredContent"]
    assert report["status"] in {"passed", "pending_confirmation"}
    assert report["workflow"]["status"] == "passed"
    delivery = report["checks_by_id"]["formal_dwg_pdf_delivery"]
    evidence = delivery["evidence"]
    assert delivery["status"] == evidence["status"] == report["status"]
    artifacts = report["artifacts"]
    outputs = {Path(a["name"]).suffix.lower() for a in artifacts}
    if report["status"] == "passed":
        assert acc_resp["isError"] is False
        assert report["delivery_allowed"] is evidence["delivery_allowed"] is True
        assert evidence["artifact_role"] == "formal_delivery"
        assert {".dwg", ".pdf"} <= outputs
    else:
        # A runner without a DWG converter may only return preview evidence.
        from cad_skill_core.cad_drivers.native_ops import _find_libredwg_cli

        assert not all(_find_libredwg_cli(tool) for tool in ("dxf2dwg", "dwg2dxf"))
        assert acc_resp["isError"] is True
        assert report["delivery_allowed"] is evidence["delivery_allowed"] is False
        assert report["summary"]["required_pending_count"] == 1
        assert "dwg_reopen_audit" in report["summary"]["missing_evidence"]
        assert evidence["driver"]["status"] == "pdf-only"
        assert evidence["artifact_role"] == "preview"
        assert not evidence["bound_files"]["delivered_dwg"]
        assert not outputs.intersection({".dwg", ".pdf"})
        assert not any(a.get("artifact_role") == "delivery" for a in artifacts)

    # Skill routing & toolchain benchmark (compatible with 9 or 10 companion skills)
    eval_rep = run_skill_routing_evaluation()
    assert eval_rep["status"] == "passed", eval_rep
    assert eval_rep["skill_count"] >= 9
    assert eval_rep["toolchain_coverage"] == 1.0
    assert eval_rep["domain_token_reduction_pct"] >= 65.0


def test_upgrade_3_four_industry_vertical_depths(tmp_path: Path) -> None:
    """Verify continuous box-girder/curved/seismic bridge, 6 electrical topologies + IEC 60909, and WWTP yard/storm."""
    # 1. Civil Bridge: continuous box girder + curved/skewed + E1/E2 seismic + 3D tendon clash
    bg = compute_box_girder_section(top_width_mm=2850.0, bottom_width_mm=1000.0, height_mm=1600.0, n_cells=1)
    assert bg["passes_efficiency"] is True and bg["jt_mm4"] > 1e9
    cont = solve_continuous_bridge_superstructure(
        spans_m=[30.0, 50.0, 30.0],
        construction_method="precast_then_continuous",
    )
    assert cont["max_sagging_uls_knm"] > 0 and cont["max_hogging_uls_knm"] < 0
    curved = compute_curved_skew_bridge_layout(spans_m=[30.0, 30.0], curve_radius_m=260.0, skew_angle_deg=18.0)
    assert curved["is_curved"] is True and curved["obtuse_shear_amplification"] > 1.0
    seis = check_bridge_seismic_e1_e2(pga_e1_g=0.10, pga_e2_g=0.22)
    assert seis["status"] == "passed"
    tend_ok = audit_3d_tendon_spatial_collision(
        [{"id": "N1", "y_mid_mm": 160, "y_end_mm": 580}, {"id": "N2", "y_mid_mm": 320, "y_end_mm": 920}]
    )
    assert tend_ok["status"] == "passed"

    full_bridge = run_full_bridge_calculation(
        {
            "girder_type": "box_girder",
            "structural_system": "continuous",
            "continuous_spans_m": [30.0, 30.0, 30.0],
            "curve_radius_m": 300.0,
            "skew_angle_deg": 15.0,
            "pga_e2_g": 0.20,
        }
    )
    assert "box_girder_section" in full_bridge
    assert "continuous_superstructure" in full_bridge
    assert "curved_skew_layout" in full_bridge
    assert full_bridge["seismic_e1_e2_check"]["status"] == "passed"

    # 2. Electrical: inner_bridge, outer_bridge, one_and_half + IEC 60909 + secondary DXF (while ring stays rejected)
    with pytest.raises(ValueError, match="环形接线"):
        normalize_bus_topology("环形接线")

    for idx, topo in enumerate(("内桥接线", "外桥接线", "3/2断路器接线")):
        out_sub = tmp_path / f"sld_{idx}"
        bundle = generate_electrical_sld_bundle(
            {
                "title": f"{topo}变电站主接线",
                "voltage_levels": [
                    {"name": "220kV", "bus": topo, "feeders": ["进线1", "进线2"], "transformers": ["1#主变", "2#主变"]},
                    {"name": "110kV", "bus": "单母分段", "feeders": ["出线1", "出线2"]},
                ],
            },
            out_sub,
            stem="substation",
        )
        assert bundle["status"] == "passed"
        dxf_art = next(a["path"] for a in bundle["artifacts"] if a["name"].endswith(".dxf"))
        aud = audit_electrical_sld(dxf_art)
        assert aud["status"] == "passed"

    sc = compute_short_circuit_and_breaker_check({"hv_voltage_kv": 110.0, "lv_voltage_kv": 10.5, "transformer_mva": 50.0})
    assert sc["status"] == "passed" and sc["lv_fault_k2"]["ip_peak_ka"] > sc["lv_fault_k2"]["ik_initial_ka"]
    sec = generate_secondary_control_dxf(tmp_path / "sec_ctrl.dxf")
    assert sec["status"] == "passed" and sec["terminal_count"] == 12

    # 3. Environmental WWTP: yard piping clash detection + valve vault + storm overflow routing
    yard = generate_wwtp_yard_piping_bundle(None, tmp_path / "wwtp_yard")
    assert yard["drawing_time_plan"]["sheet_sizes"] == {"A3": 1}
    assert yard["status"] == "passed" and yard["clash_audit"]["manhole_count"] >= 5
    bad_clash = audit_yard_piping_clashes(
        [
            {"id": "P1", "dn_mm": 800, "x1_m": 0, "y1_m": 10, "z1_invert_m": -2.0, "x2_m": 40, "y2_m": 10, "z2_invert_m": -2.1},
            {"id": "P2", "dn_mm": 600, "x1_m": 20, "y1_m": 0, "z1_invert_m": -2.1, "x2_m": 20, "y2_m": 20, "z2_invert_m": -2.2},
        ]
    )
    assert bad_clash["status"] == "failed"
    vv = generate_valve_vault_detail_dxf(tmp_path / "valve_vault.dxf", dn_mm=600)
    assert vv["status"] == "passed"
    storm = simulate_wwtp_dynamic_storm_routing({"inflow_m3_s": [0.3, 0.8, 4.5, 5.0], "receiving_stage_m": [1.2, 1.8, 2.6, 2.8]})
    assert storm["status"] == "overflow_detected" and storm["first_overflow"] is not None


def test_upgrade_4_5_6_redline_pdf_tolerance_dfm_and_enterprise_pack_via_mcp(tmp_path: Path) -> None:
    """Verify Redline PDF -> CommentLedger -> auto-revision -> reply PDF, GB/T 1800/DFM, and `.cad-pack` via MCP."""
    sb = MCPWorkspaceSandbox(tmp_path / "ws", allowed_read_roots=[tmp_path])

    # Baseline mechanical plate DXF with two holes + one dimension for grip-edit
    base_dxf = tmp_path / "plate_baseline.dxf"
    doc = ezdxf.new("R2018")
    doc.units = 4
    for lay in ("FRAME", "OUTLINE", "THIN", "DIM", "TEXT"):
        doc.layers.add(lay)
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297), (0, 0)], dxfattribs={"layer": "FRAME"})
    msp.add_lwpolyline([(80, 80), (260, 80), (260, 210), (80, 210), (80, 80)], dxfattribs={"layer": "OUTLINE"})
    c_target = msp.add_circle((130, 145), 6.0, dxfattribs={"layer": "OUTLINE"})  # Ø12 -> Ø18
    c_keep = msp.add_circle((210, 145), 8.0, dxfattribs={"layer": "OUTLINE"})    # Ø16 untouched
    dim = msp.add_linear_dim(base=(170, 62), p1=(80, 80), p2=(260, 80), dimstyle="EZDXF", dxfattribs={"layer": "DIM"})
    dim.render()
    dim_handle = str(dim.dimension.dxf.handle).upper()
    doc.saveas(base_dxf)

    # 1. Redline PDF closeout via MCP
    red_pdf = tmp_path / "review_sheet.pdf"
    create_redline_pdf_from_dxf(
        base_dxf,
        red_pdf,
        [{"id": "REV-01", "bounds_cad": [120, 135, 140, 155], "text": "将这个孔直径改为 Ø18"}],
    )
    rl_resp = call_mcp_tool(
        sb,
        "cad_redline_closeout",
        {"dxf_path": str(base_dxf), "redline_pdf_path": str(red_pdf), "auto_execute": True},
    )
    assert rl_resp["isError"] is False, rl_resp
    rl_data = rl_resp["structuredContent"]
    assert rl_data["status"] == "checks_passed"
    assert Path(rl_data["closeout_reply_pdf"]).is_file()

    # 2. Grip-edit relocation on the revised DXF via MCP (staying above [240..420]x[0..56] title-block zone)
    grip_resp = call_mcp_tool(
        sb,
        "cad_grip_edit",
        {"dxf_path": rl_data["revised_dxf"], "handle": dim_handle, "target_xy": [170.0, 68.0]},
    )
    assert grip_resp["isError"] is False, grip_resp
    gripped_dxf = grip_resp["structuredContent"]["artifacts"][0]["path"]

    # 3. GB/T 1800 fit + stackup + DFM via MCP (READ_ONLY blocks mutating-capable tool; standard sandbox executes)
    sb_ro = MCPWorkspaceSandbox(tmp_path / "ws_ro", read_only=True, allowed_read_roots=[tmp_path])
    ro_dfm_blocked = call_mcp_tool(sb_ro, "cad_tolerance_and_dfm", {"mode": "iso_fit", "callout": "Ø50 H7/p6"})
    assert ro_dfm_blocked["isError"] is True
    assert "READ_ONLY" in ro_dfm_blocked["structuredContent"]["error"]

    fit_resp = call_mcp_tool(sb, "cad_tolerance_and_dfm", {"mode": "iso_fit", "callout": "Ø50 H7/p6"})
    assert fit_resp["isError"] is False
    fit_res = fit_resp["structuredContent"]["result"]
    assert fit_res["fit_type"] == "interference"
    assert fit_res["hole"]["upper_mm"] == 0.025 and fit_res["shaft"]["lower_mm"] == 0.026

    stack = analyze_tolerance_stackup_1d(
        [
            {"name": "clevis_gap", "nominal_mm": 20.0, "upper_dev_mm": 0.05, "lower_dev_mm": 0.0, "direction": 1},
            {"name": "lug_thick", "nominal_mm": 19.8, "plus_minus_mm": 0.04, "direction": -1},
        ],
        target_min_mm=0.05,
    )
    assert stack["worst_case"]["passed"] is True

    dfm = audit_mechanical_dfm(dxf_path=gripped_dxf)
    assert dfm["status"] == "passed"

    # 4. Enterprise `.cad-pack` create + apply via MCP
    pack_info = create_enterprise_pack(
        tmp_path / "shanghai_inst",
        pack_id="sh-inst-2026",
        organization_name="上海机电装备设计院",
        org_code="SHME",
    )
    apply_resp = call_mcp_tool(
        sb,
        "cad_manage_enterprise_pack",
        {
            "action": "apply",
            "pack_path": pack_info["pack_path"],
            "source_dxf_path": gripped_dxf,
            "discipline": "MECH",
            "sequence_no": 7,
            "insert_symbols": [{"symbol": "hex_bolt_m12", "x": 50.0, "y": 150.0}],
        },
    )
    assert apply_resp["isError"] is False, apply_resp
    ent_out = apply_resp["structuredContent"]
    assert ent_out["encoded_drawing_no"] == "SHME-MECH-0007"
    final_doc = ezdxf.readfile(ent_out["output_dxf"])
    by_h = {e.dxf.handle.upper(): e for e in final_doc.modelspace()}
    assert abs(by_h[c_target.dxf.handle.upper()].dxf.radius - 9.0) < 1e-4
    assert abs(by_h[c_keep.dxf.handle.upper()].dxf.radius - 8.0) < 1e-4

    # 5. CLI `skill-eval --json` smoke check
    cli_proc = subprocess.run(
        [sys.executable, "-m", "cad_skill_core.cli", "skill-eval", "--json"],
        capture_output=True,
        text=True,
        check=True,
    )
    parsed_cli = json.loads(cli_proc.stdout)
    assert parsed_cli["status"] == "passed"
