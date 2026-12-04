"""End-to-end regression suite for GPT main@70d5f29 correctness findings and CI/MCP/Skill parity fixes."""

from __future__ import annotations

from math import hypot, isclose
from pathlib import Path

import ezdxf
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, FloatObject, NameObject, TextStringObject
import pytest

from cad_skill_core.benchmark.skill_routing_eval import run_skill_routing_evaluation
from cad_skill_core.electrical.short_circuit_and_secondary import compute_short_circuit_and_breaker_check
from cad_skill_core.hvac.auditor import audit_single_hvac_dxf
from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance
from cad_skill_core.mcp import MCPWorkspaceSandbox, call_mcp_tool, create_mcp_http_app
from cad_skill_core.mcp.mcp_app_ui import get_mcp_app_viewer_html
from cad_skill_core.mcp.registry import DOMAIN_TOOL_GROUPS, TOOLS
from cad_skill_core.revision.nl_revise import execute_nl_region_revision
from cad_skill_core.revision.post_verify import (
    _expand_leaf_primitives_with_boxes,
    verify_outside_region_geometry_preserved,
)


def _extract_all_leaf_circles_mm(dxf_path: Path) -> list[tuple[float, float, float]]:
    doc = ezdxf.readfile(dxf_path)
    leaves: list[tuple[tuple, tuple[float, float, float, float]]] = []
    for ent in doc.modelspace():
        if ent.is_alive:
            assert _expand_leaf_primitives_with_boxes(ent, 1.0, leaves, doc=doc)
    return [
        (float(sig[2]), float(sig[3]), 2.0 * float(sig[4]))
        for sig, _ in leaves
        if sig[0] == "CIRCLE" and sig[1] != "FRAME"
    ]


def _make_nested_array_holes_dxf(path: Path, *, outer_scale: float = 1.0) -> tuple[Path, str]:
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    for lyr in ("FRAME", "OUTLINE"):
        doc.layers.add(lyr)
    msp = doc.modelspace()
    msp.add_lwpolyline([(-20, -40), (340, -40), (340, 80), (-20, 80)], close=True, dxfattribs={"layer": "FRAME"})

    hole_blk = doc.blocks.new(name="LEAF_HOLE_MV")
    hole_blk.add_circle((0.0, 0.0), 5.0 / outer_scale, dxfattribs={"layer": "OUTLINE"})

    outer_blk = doc.blocks.new(name="OUTER_CARRIER_MV")
    arr = outer_blk.add_blockref("LEAF_HOLE_MV", (20.0 / outer_scale, 0.0))
    arr.dxf.column_count = 2
    arr.dxf.row_count = 1
    arr.dxf.column_spacing = 200.0 / outer_scale

    outer_ins = msp.add_blockref(
        "OUTER_CARRIER_MV",
        (0.0, 0.0),
        dxfattribs={"layer": "OUTLINE", "xscale": outer_scale, "yscale": outer_scale},
    )
    doc.saveas(path)
    return path, str(outer_ins.dxf.handle).upper()


def test_p1_1_marquee_move_nested_array_only_moves_in_box_hole_and_verifies_outside(tmp_path: Path) -> None:
    for scale in (1.0, 2.0):
        sub = tmp_path / f"scale_{scale:g}"
        sub.mkdir(parents=True, exist_ok=True)
        src, ins_h = _make_nested_array_holes_dxf(sub / "nested_move.dxf", outer_scale=scale)
        box = [0.0, -20.0, 45.0, 20.0]

        # 1. Move first hole +10 mm right (stays inside box): x=20->30, x=220 stays 220!
        res = execute_nl_region_revision(src, sub / "out_mv10", "向右平移 10 mm", region_box=box)
        assert res["status"] == "applied"
        assert res["verification"]["passed"] is True
        out_dxf = Path(res["output_path"])
        circles = sorted(_extract_all_leaf_circles_mm(out_dxf), key=lambda c: c[0])
        assert len(circles) == 2, circles
        assert hypot(circles[0][0] - 30.0, circles[0][1] - 0.0) <= 0.05
        assert hypot(circles[1][0] - 220.0, circles[1][1] - 0.0) <= 0.05

        acc = run_unified_acceptance(
            out_dxf,
            tier="light",
            baseline_dxf=src,
            authorized_handles=[ins_h],
            authorized_region_box=box,
            supersede_stale_acceptance=True,
        )
        scope_chk = next(c for c in acc["checks"] if c["id"] == "modification_scope_untouched")
        assert scope_chk["status"] == "passed", scope_chk

        # 2. Move first hole +60 mm right (crosses outside original marquee box to x=80): x=220 still stays 220!
        res_out = execute_nl_region_revision(src, sub / "out_mv60", "向右移 60 mm", region_box=box)
        assert res_out["status"] == "applied"
        circles_60 = sorted(_extract_all_leaf_circles_mm(Path(res_out["output_path"])), key=lambda c: c[0])
        assert len(circles_60) == 2
        assert hypot(circles_60[0][0] - 80.0, circles_60[0][1] - 0.0) <= 0.05
        assert hypot(circles_60[1][0] - 220.0, circles_60[1][1] - 0.0) <= 0.05

        # 3. Simulate buggy parent-block translation (both moved to 30 and 230): verifier MUST reject!
        buggy_doc = ezdxf.readfile(src)
        for e in buggy_doc.modelspace():
            if e.dxftype() == "INSERT":
                e.dxf.insert = (10.0, 0.0, 0.0)
        ok_buggy, _, viols = verify_outside_region_geometry_preserved(
            ezdxf.readfile(src),
            buggy_doc,
            box,
            allowed_translate_mm=(10.0, 0.0),
        )
        assert ok_buggy is False and viols


def _write_two_page_redline_pdf(
    pdf_path: Path,
    *,
    p1_rect_mm: tuple[float, float, float, float],
    p1_text: str,
    p2_rect_mm: tuple[float, float, float, float],
    p2_text: str,
    p2_target_hint: str | None = None,
) -> Path:
    mm_to_pt = 72.0 / 25.4
    writer = PdfWriter()
    for idx, (r_mm, txt) in enumerate(((p1_rect_mm, p1_text), (p2_rect_mm, p2_text)), start=1):
        page = writer.add_blank_page(width=420.0 * mm_to_pt, height=297.0 * mm_to_pt)
        annots = ArrayObject()
        mk = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Annot"),
                NameObject("/Subtype"): NameObject("/Square"),
                NameObject("/Rect"): ArrayObject([FloatObject(v * mm_to_pt) for v in r_mm]),
                NameObject("/Contents"): TextStringObject(txt),
            }
        )
        annots.append(writer._add_object(mk))
        if idx == 2 and p2_target_hint:
            hint_a = DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Annot"),
                    NameObject("/Subtype"): NameObject("/FreeText"),
                    NameObject("/NM"): TextStringObject("CAD_SKILL_TARGET_DXF"),
                    NameObject("/Rect"): ArrayObject([FloatObject(10.0), FloatObject(10.0), FloatObject(80.0), FloatObject(24.0)]),
                    NameObject("/Contents"): TextStringObject(p2_target_hint),
                }
            )
            annots.append(writer._add_object(hint_a))
        page[NameObject("/Annots")] = annots
    with pdf_path.open("wb") as fh:
        writer.write(fh)
    return pdf_path


def test_p1_2_multipage_redline_pdf_executes_all_pages_and_flags_ambiguous_sheets(tmp_path: Path) -> None:
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 4
    for lyr in ("FRAME", "OUTLINE"):
        doc.layers.add(lyr)
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True, dxfattribs={"layer": "FRAME"})
    h1 = msp.add_circle((120, 150), 6.0, dxfattribs={"layer": "OUTLINE"}).dxf.handle.upper()   # Ø12
    h2 = msp.add_circle((300, 150), 8.0, dxfattribs={"layer": "OUTLINE"}).dxf.handle.upper()   # Ø16
    dxf_p = tmp_path / "plate_two_holes.dxf"
    doc.saveas(dxf_p)

    # Case A: Two-page PDF targeting Hole 1 -> Ø18 on Page 1 and Hole 2 -> Ø20 on Page 2
    two_pg_pdf = _write_two_page_redline_pdf(
        tmp_path / "review_2pages.pdf",
        p1_rect_mm=(105.0, 135.0, 135.0, 165.0),
        p1_text="孔径改为 Ø18",
        p2_rect_mm=(285.0, 135.0, 315.0, 165.0),
        p2_text="孔径改为 Ø20",
    )
    sb = MCPWorkspaceSandbox(tmp_path)
    resp = call_mcp_tool(
        sb,
        "cad_redline_closeout",
        {"dxf_path": str(dxf_p), "redline_pdf_path": str(two_pg_pdf), "auto_execute": True},
    )
    assert resp["isError"] is False, resp
    sc = resp["structuredContent"]
    assert sc["page_count"] == 2
    assert sc["total_pdf_markup_count"] == 2
    assert sc["registered_markup_count"] == 2
    assert sc["executed_count"] == 2
    assert sc["status"] == "checks_passed"

    rev_doc = ezdxf.readfile(sc["revised_dxf"])
    by_h = {e.dxf.handle.upper(): e for e in rev_doc.modelspace()}
    assert isclose(2.0 * float(by_h[h1].dxf.radius), 18.0, abs_tol=0.05)
    assert isclose(2.0 * float(by_h[h2].dxf.radius), 20.0, abs_tol=0.05)

    # Case B: Page 2 belongs to an unknown/unmatched sheet ("other_sheet.dxf") -> MUST NOT report checks_passed!
    unmatched_pdf = _write_two_page_redline_pdf(
        tmp_path / "review_unmatched_p2.pdf",
        p1_rect_mm=(105.0, 135.0, 135.0, 165.0),
        p1_text="孔径改为 Ø18",
        p2_rect_mm=(285.0, 135.0, 315.0, 165.0),
        p2_text="孔径改为 Ø20",
        p2_target_hint="other_sheet_02.dxf",
    )
    resp_unm = call_mcp_tool(
        sb,
        "cad_redline_closeout",
        {"dxf_path": str(dxf_p), "redline_pdf_path": str(unmatched_pdf), "auto_execute": True},
    )
    assert resp_unm["isError"] is False
    sc_unm = resp_unm["structuredContent"]
    assert sc_unm["total_pdf_markup_count"] == 2
    assert sc_unm["registered_markup_count"] == 2
    assert len(sc_unm["pending_pages"]) == 1 and sc_unm["pending_pages"][0]["page"] == 2
    assert sc_unm["status"] == "pending_manual_review"


def test_p1_3_eight_floor_hvac_draws_all_floors_and_auditor_catches_floor_omissions(tmp_path: Path) -> None:
    app = create_mcp_http_app(workspace_root=tmp_path)
    try:
        client = TestClient(app)
        r = client.post("/api/v1/hvac/generate", json={"mode": "axonometric", "riser_count": 2, "floors": 8})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["radiator_stations_drawn"] == 16
        assert data["floor_count"] == 8
        assert isclose(float(data["roof_elevation_m"]), 26.4, abs_tol=0.05)
        assert data["hvac_audit"]["passed"] is True, data["hvac_audit"]

        dxf_p = Path(data["dxf_path"])
        doc = ezdxf.readfile(dxf_p)
        texts = [str(e.dxf.text) for e in doc.modelspace() if e.dxftype() == "TEXT"]
        joined = "\n".join(texts)
        assert "8F +23.100" in joined
        assert "屋面 +26.400" in joined
        assert "屋面 +16.500" not in joined
        rad_polys = [
            e for e in doc.modelspace()
            if e.dxftype() == "LWPOLYLINE" and str(e.dxf.get("layer", "")) == "HVAC-RADIATOR" and e.closed
        ]
        assert len(rad_polys) == 16

        # Simulate truncating 6F-8F radiators (leaving 10 out of 16): standalone & model-based audit MUST fail!
        rad_sorted_y = sorted(
            rad_polys,
            key=lambda e: min(float(p[1]) for p in e.get_points("xy")),
        )
        for hi_rad in rad_sorted_y[10:]:
            doc.modelspace().delete_entity(hi_rad)
        truncated_dxf = tmp_path / "truncated_8f.dxf"
        doc.saveas(truncated_dxf)

        standalone_rep = audit_single_hvac_dxf(truncated_dxf)
        assert standalone_rep["passed"] is False
        assert any(i["code"] == "MISSING_HVAC_GEOMETRY_ENTITIES" for i in standalone_rep["issues"])

        from cad_skill_core.hvac.models import HeatingNetworkModel

        model_obj = HeatingNetworkModel.load_json(dxf_p.parent / "hvac-network-model.json")
        model_rep = audit_single_hvac_dxf(truncated_dxf, model=model_obj)
        assert model_rep["passed"] is False
        codes = {i["code"] for i in model_rep["issues"]}
        assert "HVAC_FLOOR_RADIATOR_COUNT_MISMATCH" in codes
    finally:
        app.state.job_manager.shutdown()


def test_p1_4_wwtp_yard_piping_catches_collinear_overlapping_pressure_pipes(tmp_path: Path) -> None:
    sb = MCPWorkspaceSandbox(tmp_path)
    collinear_pipes = [
        {
            "id": "P-PR-01",
            "system": "尾水压力主管A",
            "dn_mm": 600,
            "pressure_pipe": True,
            "x1_m": 40.0,
            "y1_m": 60.0,
            "z1_invert_m": -1.60,
            "x2_m": 60.0,
            "y2_m": 60.0,
            "z2_invert_m": -1.60,
        },
        {
            "id": "P-PR-02",
            "system": "尾水压力主管B",
            "dn_mm": 600,
            "pressure_pipe": True,
            "x1_m": 40.0,
            "y1_m": 60.0,
            "z1_invert_m": -1.60,
            "x2_m": 60.0,
            "y2_m": 60.0,
            "z2_invert_m": -1.60,
        },
    ]
    resp = call_mcp_tool(
        sb,
        "cad_generate_wwtp",
        {"mode": "yard_piping", "spec": {"pipes": collinear_pipes}, "stem": "collinear_clash"},
    )
    assert resp["isError"] is True
    sc = resp["structuredContent"]
    assert sc["status"] == "failed"
    ca = sc["clash_audit"]
    assert ca["status"] == "failed"
    assert ca["crossing_count"] == 1
    ov_rec = ca["crossings"][0]
    assert ov_rec["kind"] == "collinear_overlap"
    assert ov_rec["pipes"] == ["P-PR-01", "P-PR-02"]
    assert isclose(ov_rec["overlap_length_m"], 20.0, abs_tol=1e-2)
    assert ov_rec["ok"] is False


def test_p1_5_breaker_thermal_stability_honors_documented_thermal_time_s() -> None:
    base_spec = {
        "hv_voltage_kv": 110.0,
        "lv_voltage_kv": 10.5,
        "system_short_circuit_mva": 3500.0,
        "transformer_mva": 50.0,
        "fault_clearing_time_s": 0.5,
    }
    res_doc_key = compute_short_circuit_and_breaker_check(
        {
            **base_spec,
            "hv_breaker": {
                "model": "LW36-126",
                "rated_breaking_ka": 40.0,
                "rated_peak_ka": 100.0,
                "rated_thermal_ka": 10.0,
                "thermal_time_s": 1.0,
            },
        }
    )
    hv_chk = res_doc_key["breaker_checks"]["hv"]
    assert hv_chk["thermal_time_s"] == 1.0
    assert hv_chk["adopted_thermal_time_s"] == 1.0
    assert isclose(hv_chk["capacity_i2t_ka2s"], 100.0, abs_tol=1e-3)
    assert hv_chk["demand_i2t_ka2s"] > 180.0
    assert hv_chk["thermal_stability_ok"] is False
    assert hv_chk["passed"] is False
    assert res_doc_key["status"] == "failed"

    res_legacy_key = compute_short_circuit_and_breaker_check(
        {
            **base_spec,
            "hv_breaker": {
                "model": "LW36-126",
                "rated_breaking_ka": 40.0,
                "rated_peak_ka": 100.0,
                "rated_thermal_ka": 10.0,
                "rated_thermal_time_s": 1.0,
            },
        }
    )
    assert res_legacy_key["breaker_checks"]["hv"]["capacity_i2t_ka2s"] == hv_chk["capacity_i2t_ka2s"]
    assert res_legacy_key["status"] == "failed"


def test_mcp_app_button_domain_groups_zero_orphans_and_skill_eval(tmp_path: Path) -> None:
    # 1. MCP App viewer retains backward-compatible button text
    assert "框选提问/改图" in get_mcp_app_viewer_html()

    # 2. Zero orphan tools across DOMAIN_TOOL_GROUPS
    all_tool_names = {t.name for t in TOOLS}
    grouped_names = set().union(*DOMAIN_TOOL_GROUPS.values())
    assert all_tool_names == grouped_names, f"orphan tools: {all_tool_names - grouped_names}"
    assert "cad_live_draw" in DOMAIN_TOOL_GROUPS["mechanical"]
    assert "cad_run_cad1k_eval" in DOMAIN_TOOL_GROUPS["standards"]

    # 3. Parametric MCP `cad_generate_hvac` works without external base_dxf_path
    sb = MCPWorkspaceSandbox(tmp_path)
    hvac_mcp = call_mcp_tool(
        sb,
        "cad_generate_hvac",
        {"mode": "axonometric", "riser_count": 2, "floors": 6},
    )
    assert hvac_mcp["isError"] is False, hvac_mcp
    assert hvac_mcp["structuredContent"]["radiator_stations_drawn"] == 12
    assert hvac_mcp["structuredContent"]["hvac_audit"]["passed"] is True

    # 4. Deterministic 9-skill & 42-tool routing eval passes with 100% accuracy
    eval_rep = run_skill_routing_evaluation()
    assert eval_rep["status"] == "passed", eval_rep
    assert eval_rep["top1_skill_accuracy"] == 1.0
    assert eval_rep["toolchain_coverage"] == 1.0
    assert eval_rep["domain_token_reduction_pct"] >= 65.0
