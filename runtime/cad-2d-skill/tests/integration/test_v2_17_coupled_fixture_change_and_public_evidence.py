"""Integration tests for coupled fixture engineering changes, mate constraints, SWMM boundary disclosure, and public evidence (`v2.17`)."""

from __future__ import annotations

from pathlib import Path

import ezdxf
from fastapi.testclient import TestClient
import pytest

from cad_skill_core.benchmark.public_evidence import run_public_out_of_sample_evidence_suite
from cad_skill_core.environmental.wwtp_drawings import audit_wwtp_hydraulics
from cad_skill_core.mcp import create_mcp_http_app
from cad_skill_core.modeling3d.fixture_change_engine import (
    run_three_round_fixture_change_acceptance,
)


def test_fixture_baseplate_thicken_5mm_propagates_3d_section_bom_and_confirmations(tmp_path: Path) -> None:
    """Verify HTTP `/api/v1/fixture/propagate-change` handles '把这套夹具的底板加厚 5 mm':
    updates 3D STEP, mated bushing Z, GB/T 70.1 screw M8x30 -> M8x35, 2D section DXF & BOM,
    and explicitly separates `auto_updated_items` from `engineer_confirmation_required`.
    """
    ws = tmp_path / "fixture_http_ws"
    app = create_mcp_http_app(ws)
    client = TestClient(app)
    try:
        # 1. Generate baseline JZ-03-00 Drilling Jig Assembly (base_thickness = 18 mm, M8x30)
        r0 = client.post("/api/v1/fixture/propagate-change", json={"mode": "propagate"})
        assert r0.status_code == 200, r0.text
        base_res = r0.json()
        assert base_res["status"] == "passed"
        assert base_res["config"]["base_thickness"] == pytest.approx(18.0)
        assert base_res["solved_state"]["fastener_spec_str"] == "GB/T 70.1 M8×30"
        assert base_res["solved_state"]["total_assembled_height_mm"] == pytest.approx(40.0)

        # 2. Apply NL engineering change: "把这套夹具的底板加厚 5 mm" inheriting baseline_task_id
        r1 = client.post(
            "/api/v1/fixture/propagate-change",
            json={
                "mode": "propagate",
                "baseline_task_id": base_res["task_id"],
                "change_prompt": "把这套夹具的底板加厚 5 mm",
            },
        )
        assert r1.status_code == 200, r1.text
        chg = r1.json()
        assert chg["status"] == "passed"
        assert chg["changed_parameters"] == {"base_thickness": {"before": 18.0, "after": 23.0}}

        # Selective DAG recomputation: mounting_hole_pattern XY grid was NOT affected and is reused!
        assert "mounting_hole_pattern" in chg["reused_steps"]
        assert "fastener_mates_and_selection" in chg["rebuilt_steps"]
        assert "bom_schedule" in chg["rebuilt_steps"]

        # Mated bushing shifted +5 mm in Z, screw upgraded M8x30 -> M8x35, zero mate residual
        solved = chg["solved_state"]
        assert solved["total_assembled_height_mm"] == pytest.approx(45.0)
        assert solved["clamped_web_mm"] == pytest.approx(14.5)
        assert solved["fastener_spec_str"] == "GB/T 70.1 M8×35"
        assert all(m["residual_mm"] == pytest.approx(0.0) for m in solved["mates"])

        # Auto-updated vs Engineer-confirmation items both populated clearly
        auto_cats = {item["category"] for item in chg["auto_updated_items"]}
        assert {
            "3d_and_section_base_thickness",
            "mated_components_z_reposition",
            "counterbore_seat_and_clamping_web",
            "fastener_length_and_bom",
        }.issubset(auto_cats)
        confirm_ids = {item["item_id"] for item in chg["engineer_confirmation_required"]}
        assert "confirm_counterbore_depth_policy" in confirm_ids
        assert "confirm_subplate_blind_tap_depth" in confirm_ids

        # Reopen 2D `.dxf` and 3D `.step` on disk to verify physical geometry, dimensions, and BOM text
        step_path = Path(chg["deliverables"]["step_3d_path"])
        dxf_path = Path(chg["deliverables"]["sheet_2d_dxf_path"])
        assert step_path.is_file() and step_path.stat().st_size > 1000
        reopened = ezdxf.readfile(dxf_path)
        msp = reopened.modelspace()
        assert len(list(msp.query("HATCH"))) >= 4
        texts = [str(e.dxf.get("text", "")).strip() for e in msp if e.dxftype() == "TEXT"]
        assert any("GB/T 70.1 M8×35" in t for t in texts)
        assert not any("GB/T 70.1 M8×30" in t for t in texts)
        assert any("156×100×23" in t for t in texts)
        meas_vals = [float(d.get_measurement()) for d in msp.query("DIMENSION")]
        assert any(abs(v - 23.0) < 0.15 for v in meas_vals)
        assert any(abs(v - 45.0) < 0.15 for v in meas_vals)
    finally:
        app.state.job_manager.shutdown()


def test_three_round_fixture_acceptance_wwtp_swmm_boundary_and_public_evidence(tmp_path: Path) -> None:
    """Verify 3-round continuous fixture changes, WWTP dynamic storm-overflow warning, and 17-sheet public evidence report."""
    # 1. WWTP steady-state check vs dynamic storm-surge overflow boundary disclosure
    wwtp_audit = audit_wwtp_hydraulics(
        {
            "receiving_flood_level_m": 1.10,
            "query": "暴雨顶托时，进厂管上游哪个节点先溢流？",
        }
    )
    assert wwtp_audit["status"] == "passed"
    assert wwtp_audit["needs_external_dynamic_model"] is True
    assert wwtp_audit["analysis_scope"]["model_type"] == "steady_state_profile_check"
    assert any(i["code"] == "DYNAMIC_HYDRAULIC_MODEL_REQUIRED" for i in wwtp_audit["issues"])

    # 2. Full public out-of-sample + 3-round coupled fixture evidence suite
    ev = run_public_out_of_sample_evidence_suite(tmp_path / "public_evidence")
    assert ev["passed"] is True, ev["headline_metrics"]
    hm = ev["headline_metrics"]
    assert hm["total_evaluated_sheets"] == 17
    assert hm["first_try_correct_sheets"] == 17
    assert hm["first_try_accuracy"] == 1.0
    assert hm["total_manual_corrections_with_skill"] == 0
    assert hm["total_manual_corrections_baseline"] >= 40
    assert hm["out_of_scope_collateral_edits"] == 0

    fx3 = ev["suites"]["drilling_jig_3round_coupled_change"]
    assert fx3["passed"] is True
    # Round 1: M8x30 -> M8x35; Round 2: pitch 112x64 reuses base_plate_solid & locating_boss; Round 3: M10x35
    r1, r2, r3 = fx3["rounds"]
    assert r1["fastener_spec_after"] == "GB/T 70.1 M8×35"
    assert "base_plate_solid" in r2["reused_steps"]
    assert "locating_boss_and_bushing_mate" in r2["reused_steps"]
    assert r3["fastener_spec_after"] == "GB/T 70.1 M10×35"
    assert "沉孔⌀17.5×10.5" in r3["cbore_callout_after"]

    assert Path(ev["report_json_path"]).is_file()
    md_summary = Path(ev["report_markdown_path"]).read_text(encoding="utf-8")
    assert "17 / 17" in md_summary
    assert "EPA SWMM" in md_summary
