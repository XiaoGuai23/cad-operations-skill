"""Delivery driver selection must not promote ordinary light checks to delivery."""

from inspect import signature

import ezdxf
from fastapi.testclient import TestClient
import pytest

from cad_skill_core import cli
from cad_skill_core.cad_drivers.delivery_evidence import run_formal_delivery_verification
from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance
from cad_skill_core.mcp import create_mcp_http_app, registry
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox


def test_formal_delivery_defaults_to_opensource():
    for function in (run_formal_delivery_verification, run_unified_acceptance):
        assert signature(function).parameters["driver_preference"].default == "opensource"
    parser = cli._parser()
    args = ["acceptance", "part.dxf", "--tier", "delivery"]
    assert parser.parse_args(args).driver_preference == "opensource"
    for driver in ("auto", "autocad", "zwcad", "gstarcad"):
        assert parser.parse_args([*args, "--driver", driver]).driver_preference == driver


@pytest.fixture
def recorded_acceptance(tmp_path, monkeypatch):
    source = tmp_path / "part.dxf"
    doc = ezdxf.new()
    doc.modelspace().add_line((0, 0), (10, 10))
    doc.saveas(source)
    calls = []

    def record(path, **kwargs):
        calls.append(kwargs)
        return {"status": "passed", "checks_by_id": {"formal_dwg_pdf_delivery": {"evidence": {}}}}

    monkeypatch.setattr(registry, "run_unified_acceptance", record)
    return {"dxf_path": str(source)}, calls


@pytest.mark.parametrize(("endpoint", "fields", "tier_key"), [
    ("score", {"include_unified_acceptance": True}, "acceptance_tier"),
    ("acceptance", {}, "tier"),
    ("acceptance", {"visual_gate": True}, "tier"),
])
def test_http_preserves_explicit_driver_intent(tmp_path, recorded_acceptance, endpoint, fields, tier_key):
    source, calls = recorded_acceptance
    app = create_mcp_http_app(tmp_path, read_only=False)
    with TestClient(app) as client:
        def check(options, expected_run, expected_driver="opensource"):
            calls.clear()
            response = client.post(f"/api/v1/tasks/{endpoint}", json={**source, **fields, **options})
            assert response.status_code == 200, response.text
            assert len(calls) == 1
            assert calls[0]["driver_preference"] == expected_driver
            assert calls[0]["run_native_delivery"] is expected_run
            if not fields.get("visual_gate"):
                assert (calls[0]["output_report_path"] is not None) == (
                    expected_run is True or options.get(tier_key) == "delivery"
                )

        check({}, False if fields.get("visual_gate") else None)
        check({tier_key: "delivery"}, True if fields.get("visual_gate") else None)
        check({"driver_preference": "opensource"}, True)
        check({"driver_preference": "opensource", "run_native_delivery": False}, False)
        check({tier_key: "delivery", "driver_preference": "autocad"}, True if fields.get("visual_gate") else None, "autocad")


def test_read_only_score_never_starts_delivery(tmp_path, recorded_acceptance):
    source, calls = recorded_acceptance
    sandbox = MCPWorkspaceSandbox(tmp_path, read_only=True)
    args = {**source, "include_unified_acceptance": True}
    for options in ({}, {"driver_preference": "opensource"}):
        result = registry.call_mcp_tool(sandbox, "cad_score_drawing", {**args, **options})
        assert not result["isError"], result
        assert calls[-1]["run_native_delivery"] is False
        assert calls[-1]["output_report_path"] is None
    for options in ({"acceptance_tier": "delivery"}, {"run_native_delivery": True}):
        result = registry.call_mcp_tool(sandbox, "cad_score_drawing", {**args, **options})
        assert result["isError"] and "READ_ONLY" in result["structuredContent"]["error"]
    assert len(calls) == 2
