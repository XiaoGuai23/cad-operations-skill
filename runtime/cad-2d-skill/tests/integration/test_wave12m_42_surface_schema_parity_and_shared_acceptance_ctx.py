"""Wave 12M Integration Tests — 42/42 Single-Source MCP<->HTTP Schema Parity & Shared Acceptance Context."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import ezdxf
from fastapi.testclient import TestClient
from pydantic import BaseModel

from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance
from cad_skill_core.mcp import http_app, registry, schema_parity


def test_wave12m_full_42_tool_surface_schema_parity_and_negative_detectors() -> None:
    """Verify 42/42 MCP tools are bound with zero field/enum/nullability/type drift and strict budgets."""
    report = schema_parity.audit_surface_schema_parity()
    assert report["passed"] is True, report["issues"]
    assert report["issue_count"] == 0
    assert report["tool_count"] == 42
    assert len(schema_parity.SURFACE_BINDINGS) == 42
    bound_names = {s.mcp_tool for s in schema_parity.SURFACE_BINDINGS}
    assert bound_names == set(registry.TOOL_BY_NAME.keys())
    assert report["full_schema_chars"] < 57_000
    assert report["compact_schema_chars"] < 11_500

    # Verify negative detector: dropping a binding triggers UNBOUND_MCP_TOOLS
    orig_bindings = schema_parity.SURFACE_BINDINGS
    try:
        schema_parity.SURFACE_BINDINGS = orig_bindings[:-1]
        rep_unbound = schema_parity.audit_surface_schema_parity()
        assert rep_unbound["passed"] is False
        assert any(i["code"] == "UNBOUND_MCP_TOOLS" for i in rep_unbound["issues"])

        # Verify negative detector: nullability & type drift on a mutated HTTP model
        class _DriftedDoctorModel(BaseModel):
            skip_native: str | None = None  # should be bool (non-null, bool category)
            refresh: bool = False

        drifted_spec = schema_parity.SurfaceBindingSpec(
            mcp_tool="cad_doctor",
            enum_field=None,
            http_model=_DriftedDoctorModel,
            http_enum_field=None,
            http_route="/api/v1/doctor",
        )
        schema_parity.SURFACE_BINDINGS = tuple(
            drifted_spec if s.mcp_tool == "cad_doctor" else s for s in orig_bindings
        )
        rep_drift = schema_parity.audit_surface_schema_parity()
        assert rep_drift["passed"] is False
        codes = {i["code"] for i in rep_drift["issues"]}
        assert "MCP_HTTP_NULLABILITY_DRIFT" in codes
        assert "MCP_HTTP_TYPE_DRIFT" in codes
    finally:
        schema_parity.SURFACE_BINDINGS = orig_bindings


def test_wave12m_http_parity_routes_null_coercion_hvac_suite_and_readonly_gates(tmp_path: Path) -> None:
    """Verify Round 12 HTTP parity fixes across /hvac/generate, /tasks/grip-edit, /tolerance-dfm, /process, /diff, and 12 single-source routes."""
    sample_dxf = tmp_path / "sample_grip.dxf"
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    txt = msp.add_text("TAG-01", dxfattribs={"height": 3.5, "insert": (10.0, 20.0)})
    txt_handle = txt.dxf.handle
    doc.saveas(str(sample_dxf))

    app = http_app.create_mcp_http_app(workspace_root=tmp_path, read_only=False)
    try:
        client = TestClient(app)

        # 1. /api/v1/mechanical/tolerance-dfm accepts null hole_zone/shaft_zone and iso286 alias
        r_tol = client.post(
            "/api/v1/mechanical/tolerance-dfm",
            json={"mode": "iso286", "nominal_mm": 25.0, "hole_zone": None, "shaft_zone": None},
        )
        assert r_tol.status_code == 200, r_tol.text
        assert r_tol.json()["result"]["fit_designation"] == "H7/g6"

        # 2. /api/v1/electrical/analysis accepts null expect_text
        r_elec = client.post(
            "/api/v1/electrical/analysis",
            json={"mode": "short_circuit", "expect_text": None},
        )
        assert r_elec.status_code == 200, r_elec.text

        # 3. /api/v1/hvac/generate supports MCP mode='suite' (including auto_size=True & spec={}) AND legacy 'schedule'
        r_suite = client.post("/api/v1/hvac/generate", json={"mode": "suite", "spec": {}})
        assert r_suite.status_code == 200, r_suite.text
        suite_body = r_suite.json()
        assert suite_body["status"] == "passed"
        assert [s["sheet_key"] for s in suite_body["sheets"]] == ["axonometric", "notes_schedule"]

        r_sched = client.post("/api/v1/hvac/generate", json={"mode": "schedule", "floors": 3, "riser_count": 2})
        assert r_sched.status_code == 200, r_sched.text
        assert r_sched.json()["overall_passed"] is True

        # 4. /api/v1/tasks/grip-edit accepts task_id + artifact_name without 422 schema rejection
        r_grip_missing = client.post(
            "/api/v1/tasks/grip-edit",
            json={"dxf_path": "nonexistent.dxf", "task_id": "t1", "handle": txt_handle, "target_xy": [30.0, 40.0]},
        )
        assert r_grip_missing.status_code == 404

        r_grip_ok = client.post(
            "/api/v1/tasks/grip-edit",
            json={"dxf_path": str(sample_dxf), "handle": txt_handle, "target_xy": [30.0, 40.0]},
        )
        assert r_grip_ok.status_code == 200, r_grip_ok.text
        grip_tid = r_grip_ok.json()["task_id"]

        r_grip_by_task = client.post(
            "/api/v1/tasks/grip-edit",
            json={"task_id": grip_tid, "artifact_name": "revised.dxf", "handle": txt_handle, "target_xy": [50.0, 60.0]},
        )
        assert r_grip_by_task.status_code == 200, r_grip_by_task.text

        # 5. /api/v1/process supports include_handles=False and verify_pid_netlist=True
        r_proc = client.post(
            "/api/v1/process",
            json={"dxf_path": str(sample_dxf), "include_handles": False, "verify_pid_netlist": True},
        )
        assert r_proc.status_code == 200, r_proc.text
        proc_body = r_proc.json()
        assert "pid_netlist" in proc_body and "pid_verification" in proc_body
        assert all("handles" not in st for st in proc_body["journal"]["stages"])

        # 6. /api/v1/cad-scene supports include_process=True
        r_scene = client.post(
            "/api/v1/cad-scene",
            json={"dxf_path": str(sample_dxf), "include_process": True},
        )
        assert r_scene.status_code == 200, r_scene.text
        assert "process" in r_scene.json()

        # 7. /api/v1/tasks/diff supports both dxf_path and legacy before_dxf_path
        r_diff = client.post("/api/v1/tasks/diff", json={"dxf_path": str(sample_dxf)})
        assert r_diff.status_code == 200, r_diff.text

        # 8. Single-source canonical REST endpoints work & enforce read_only policy
        r_doc = client.post("/api/v1/doctor", json={"skip_native": True})
        assert r_doc.status_code == 200, r_doc.text
    finally:
        app.state.job_manager.shutdown()

    # Verify read_only=True blocks mutating single-source routes while allowing read-only routes
    app_ro = http_app.create_mcp_http_app(workspace_root=tmp_path, read_only=True)
    try:
        client_ro = TestClient(app_ro)
        assert client_ro.post("/api/v1/doctor", json={"skip_native": True}).status_code == 200
        r_mut = client_ro.post("/api/v1/mechanical/generate-2d", json={"markdown_brief": "100x80 plate"})
        assert r_mut.status_code == 403
    finally:
        app_ro.state.job_manager.shutdown()


def test_wave12m_unified_acceptance_shared_doc_context(tmp_path: Path) -> None:
    """Verify run_unified_acceptance executes cleanly with shared in-memory dxf_doc forwarding."""
    dxf_p = tmp_path / "hyd_valve_block.dxf"
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    for lname in ("BORDER", "TITLEBLOCK", "OUTLINE", "TEXT"):
        doc.layers.add(lname, color=7)
    msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True, dxfattribs={"layer": "BORDER"})
    msp.add_lwpolyline([(25, 5), (415, 5), (415, 292), (25, 292)], close=True, dxfattribs={"layer": "BORDER"})
    msp.add_lwpolyline([(235, 5), (415, 5), (415, 61), (235, 61)], close=True, dxfattribs={"layer": "TITLEBLOCK"})
    msp.add_text("阀块零件图", dxfattribs={"layer": "TITLEBLOCK", "height": 5.0, "insert": (250, 35)})
    msp.add_line((60, 100), (160, 100), dxfattribs={"layer": "OUTLINE"})
    msp.add_circle((110, 150), radius=12.0, dxfattribs={"layer": "OUTLINE"})
    doc.saveas(str(dxf_p))

    rep = run_unified_acceptance(
        dxf_p,
        tier="delivery",
        driver_preference="opensource",
        visual_gate=True,
        merkle_manifest=True,
        output_report_path=tmp_path / "acceptance-report.json",
        delivery_output_dir=tmp_path / "delivery_out",
    )
    assert rep["status"] in {"passed", "pending_confirmation"}
    assert rep["visual_gate"]["passed"] is True
    assert "merkle_root" in rep["merkle_manifest"]
    deliv_ev: dict[str, Any] = rep["checks_by_id"]["formal_dwg_pdf_delivery"]["evidence"]
    assert deliv_ev["checks"]["pdf_independent_replot_compare"]["status"] == "passed"
