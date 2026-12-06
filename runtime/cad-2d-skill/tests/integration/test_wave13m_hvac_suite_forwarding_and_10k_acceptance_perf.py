"""Wave 13M Integration & Performance Regression Suite:
1. `[R13-P2-14]` `/api/v1/hvac/generate` (`mode='suite'`) & `cad_generate_hvac` full forwarding of
   `return_arrangement='direct'` vs `'reverse'`, plus 42/42 single-source MCP↔HTTP schema parity & token budget gates.
2. `[W13-Perf-6a]` `run_unified_acceptance` 10,001-entity fast geometry-association early-out, non-mutating
   `legacy_audit` ordering prior to `doc.audit()`, and cached `doc.audit()` summary.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import time

import ezdxf
from fastapi.testclient import TestClient

from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance
from cad_skill_core.mcp.http_app import create_mcp_http_app
from cad_skill_core.mcp.schema_parity import SURFACE_BINDINGS, audit_surface_schema_parity


def _ci_mult() -> float:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        return 6.0 if os.name == "nt" else 4.0
    return 1.0


def test_wave13m_hvac_suite_return_arrangement_direct_vs_reverse_and_schema_parity(tmp_path: Path) -> None:
    """Verify [R13-P2-14] `/api/v1/hvac/generate` honors `return_arrangement='direct'` in `mode='suite'`."""
    parity = audit_surface_schema_parity()
    assert parity["passed"] is True, parity
    assert parity["issue_count"] == 0
    assert len(SURFACE_BINDINGS) == 42
    assert parity["full_schema_chars"] < 57_000
    assert parity["compact_schema_chars"] < 11_500

    app = create_mcp_http_app(workspace_root=tmp_path)
    client = TestClient(app)

    r_dir = client.post(
        "/api/v1/hvac/generate",
        json={
            "mode": "suite",
            "return_arrangement": "direct",
            "riser_count": 4,
            "floors": 5,
            "export_pdf_png": False,
        },
    )
    assert r_dir.status_code == 200, r_dir.text
    body_dir = r_dir.json()
    assert body_dir["status"] == "passed"
    assert body_dir["return_arrangement"] == "direct_return"
    assert body_dir["parameters"]["return_arrangement"] == "direct_return"
    model_dir = json.loads(Path(body_dir["model_path"]).read_text(encoding="utf-8"))
    assert model_dir["parameters"]["return_arrangement"] == "direct_return"
    assert any("异程式" in n for n in model_dir["design_notes"])
    assert not any(seg["role"] == "total_return_main" for seg in model_dir["pipe_segments"])

    r_rev = client.post(
        "/api/v1/hvac/generate",
        json={
            "mode": "suite",
            "return_arrangement": "reverse",
            "riser_count": 4,
            "floors": 5,
            "export_pdf_png": False,
        },
    )
    assert r_rev.status_code == 200, r_rev.text
    body_rev = r_rev.json()
    assert body_rev["status"] == "passed"
    assert body_rev["return_arrangement"] == "reverse_return"
    assert body_rev["parameters"]["return_arrangement"] == "reverse_return"
    model_rev = json.loads(Path(body_rev["model_path"]).read_text(encoding="utf-8"))
    assert model_rev["parameters"]["return_arrangement"] == "reverse_return"
    assert any("同程式" in n for n in model_rev["design_notes"])
    assert any(seg["role"] == "total_return_main" for seg in model_rev["pipe_segments"])


def test_wave13m_unified_acceptance_10k_perf_and_dimension_tamper_non_regression(tmp_path: Path) -> None:
    """Verify [W13-Perf-6a] 10,001-entity acceptance latency and 100% dimension tamper detection."""
    mult = _ci_mult()
    dxf_10k = tmp_path / "w13_e2e_10k.dxf"
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    for ln in ("OUTLINE", "CENTER", "DIM", "TEXT"):
        doc.layers.add(ln)
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True, dxfattribs={"layer": "OUTLINE"})
    for i in range(8500):
        x = 10.0 + (i % 100) * 3.8
        y = 10.0 + (i // 100) * 3.2
        msp.add_line((x, y), (x + 2.8, y), dxfattribs={"layer": "OUTLINE"})
    for i in range(1500):
        x = 12.0 + (i % 50) * 7.8
        y = 12.0 + (i // 50) * 9.0
        msp.add_text(f"标注T{i}", dxfattribs={"layer": "TEXT", "height": 2.5, "insert": (x, y)})
    doc.saveas(dxf_10k)

    t0 = time.perf_counter()
    rep_cold = run_unified_acceptance(dxf_10k)
    cold_ms = (time.perf_counter() - t0) * 1000.0
    assert rep_cold["status"] == "passed"

    warm_samples: list[float] = []
    for _ in range(3):
        tw = time.perf_counter()
        rep_warm = run_unified_acceptance(dxf_10k)
        warm_samples.append((time.perf_counter() - tw) * 1000.0)
        assert rep_warm["status"] == "passed"

    # Before WP-13A lands analytic TEXT bbox in legacy_audit, warm is ~125ms; after WP-13A lands, warm drops <60ms!
    assert min(warm_samples) < 160.0 * mult, f"10k warm acceptance took {warm_samples} ms (cold={cold_ms:.2f} ms)"

    # Non-regression: tampered linear DIMENSION must still fail geometry_and_dimension_truth
    tampered_dxf = tmp_path / "tampered_dim.dxf"
    tdoc = ezdxf.new("R2010")
    tdoc.header["$INSUNITS"] = 4
    tmsp = tdoc.modelspace()
    tmsp.add_line((0.0, 0.0), (100.0, 0.0))
    dim = tmsp.add_linear_dim(base=(0.0, 15.0), p1=(0.0, 0.0), p2=(100.0, 0.0), text="250")
    dim.render()
    tdoc.saveas(tampered_dxf)
    rep_tamp = run_unified_acceptance(tampered_dxf)
    assert rep_tamp["status"] == "failed"
    assert rep_tamp["checks_by_id"]["geometry_and_dimension_truth"]["status"] == "failed"
