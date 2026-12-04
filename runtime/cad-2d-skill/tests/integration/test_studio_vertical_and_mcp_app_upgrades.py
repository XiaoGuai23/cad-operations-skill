"""End-to-end integration tests for Studio 2.0 vertical HTTP routes, strict CSP, and upgraded MCP App viewer."""

from __future__ import annotations

import base64
import json
from pathlib import Path
import re
import shutil
import subprocess

import ezdxf
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, FloatObject, NameObject, TextStringObject

from cad_skill_core.mcp import create_mcp_http_app
from cad_skill_core.mcp.mcp_app_ui import get_mcp_app_viewer_html
from cad_skill_core.mcp.studio_ui import render_studio_html


def _make_flange_dxf(path: Path) -> Path:
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 4
    for lyr in ("FRAME", "OUTLINE", "CENTER", "DIM"):
        if lyr not in doc.layers:
            doc.layers.add(lyr)
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True, dxfattribs={"layer": "FRAME"})
    msp.add_circle((200, 150), 70.0, dxfattribs={"layer": "OUTLINE"})
    msp.add_circle((200, 150), 24.0, dxfattribs={"layer": "OUTLINE"})
    msp.add_circle((250, 150), 6.0, dxfattribs={"layer": "OUTLINE"})
    doc.saveas(path)
    return path


def _make_redline_pdf(path: Path) -> Path:
    mm_to_pt = 72.0 / 25.4
    writer = PdfWriter()
    page = writer.add_blank_page(width=420.0 * mm_to_pt, height=297.0 * mm_to_pt)
    # Cloud/rect around the (250, 150) R=6 (dia=12) hole in bottom-left PDF coordinates
    x0 = 238.0 * mm_to_pt
    x1 = 262.0 * mm_to_pt
    y0 = 138.0 * mm_to_pt
    y1 = 162.0 * mm_to_pt
    annot = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Square"),
            NameObject("/Rect"): ArrayObject([FloatObject(x0), FloatObject(y0), FloatObject(x1), FloatObject(y1)]),
            NameObject("/C"): ArrayObject([FloatObject(0.92), FloatObject(0.10), FloatObject(0.10)]),
            NameObject("/Contents"): TextStringObject("把孔改成Φ16"),
        }
    )
    page[NameObject("/Annots")] = ArrayObject([writer._add_object(annot)])
    with path.open("wb") as fh:
        writer.write(fh)
    return path


def test_studio_html_has_zero_inline_event_handlers_and_new_controls() -> None:
    for z in ("all", "mech", "civil", "env", "elec"):
        html = render_studio_html(initial_zone=z)
        # Strip <script> and <style> blocks to inspect pure HTML markup & template attributes
        markup_only = re.sub(r"<script\b[^>]*>.*?</script>", "", html, flags=re.DOTALL | re.IGNORECASE)
        markup_only = re.sub(r"<style\b[^>]*>.*?</style>", "", markup_only, flags=re.DOTALL | re.IGNORECASE)
        inline_handlers = re.findall(r"\bon[a-z]+\s*=", markup_only, flags=re.IGNORECASE)
        assert inline_handlers == [], f"inline event handler violates Studio CSP in zone={z}: {inline_handlers}"

    full_html = render_studio_html()
    # Check JS template strings inside render_studio_html also contain zero inline onclick=/onchange=
    assert 'onclick="' not in full_html
    assert 'onchange="' not in full_html
    for expected_id in (
        "selAcceptanceDriver",
        "selAcceptanceCtb",
        "tolCallout",
        "cadPackOrg",
        "loft_3d",
        "sweep_3d",
        "shell_3d",
        "boolean_csg_3d",
        "3/2断路器接线",
        "brgSuperType",
        "envMode",
        "hvacSheetMode",
        "ir_add_bolt_circle",
    ):
        assert expected_id in full_html, f"missing Studio 2.0 control: {expected_id}"


def test_mcp_app_viewer_js_syntax_and_strict_enclosed_hit_testing(tmp_path: Path) -> None:
    viewer_html = get_mcp_app_viewer_html()
    assert "hitTestSingleClick" in viewer_html
    assert "e.isComposing || e.keyCode === 229" in viewer_html
    assert "btnUndo" in viewer_html and "btnVecDiff" in viewer_html

    node_bin = shutil.which("node")
    if not node_bin:
        return
    m = re.search(r"<script>(.*)</script>", viewer_html, flags=re.DOTALL)
    assert m is not None
    script_js = tmp_path / "mcp_viewer_script.js"
    script_js.write_text(m.group(1), encoding="utf-8")
    chk = subprocess.run([node_bin, "--check", str(script_js)], capture_output=True, text=True, check=False)
    assert chk.returncode == 0, f"mcp_app_ui.py JS syntax error: {chk.stderr}"


def test_studio_new_vertical_endpoints_and_opensource_acceptance(tmp_path: Path) -> None:
    ws = tmp_path / "studio_ws"
    app = create_mcp_http_app(ws)
    client = TestClient(app)
    try:
        dxf_p = _make_flange_dxf(ws / "flange_base.dxf")

        # 1. Mechanical GB/T 1800 fit + 1D stackup + DFM audit
        r_fit = client.post("/api/v1/mechanical/tolerance-dfm", json={"mode": "iso_fit", "callout": "Ø40 H7/g6"})
        assert r_fit.status_code == 200, r_fit.text
        assert r_fit.json()["result"]["fit_type"] == "clearance"

        # 2. Enterprise .cad-pack.zip create -> upload -> apply
        r_pack = client.post(
            "/api/v1/standards/enterprise-pack",
            json={"action": "create", "pack_id": "ecdi-pack", "organization_name": "测试设计院", "org_code": "ECDI"},
        )
        assert r_pack.status_code == 200, r_pack.text
        pack_body = r_pack.json()
        assert pack_body["artifacts"] and pack_body["artifacts"][0]["download_url"].endswith(".cad-pack.zip")
        dl_zip = client.get(pack_body["artifacts"][0]["download_url"])
        assert dl_zip.status_code == 200 and len(dl_zip.content) > 200

        up_zip = client.post(
            "/api/v1/uploads",
            json={"filename": "ecdi-pack.cad-pack.zip", "content_base64": base64.b64encode(dl_zip.content).decode("ascii")},
        )
        assert up_zip.status_code == 200, up_zip.text
        assert up_zip.json()["is_cad_pack"] is True

        r_apply = client.post(
            "/api/v1/standards/enterprise-pack",
            json={"action": "apply", "pack_path": up_zip.json()["uploaded_path"], "source_dxf_path": str(dxf_p)},
        )
        assert r_apply.status_code == 200, r_apply.text
        assert r_apply.json()["scene"] is not None and r_apply.json()["artifacts"]

        # 3. Electrical IEC 60909 short-circuit & DC anti-pumping secondary schematic DXF
        r_sc = client.post(
            "/api/v1/electrical/analysis",
            json={"mode": "short_circuit", "spec": {"hv_voltage_kv": 110, "lv_voltage_kv": 10.5, "transformer_mva": 50}},
        )
        assert r_sc.status_code == 200, r_sc.text
        assert "hv_fault_k1" in r_sc.json()["result"]

        r_sec = client.post("/api/v1/electrical/analysis", json={"mode": "secondary_schematic", "spec": {"dc_voltage_v": 220}})
        assert r_sec.status_code == 200, r_sec.text
        assert r_sec.json()["scene"] is not None and r_sec.json()["artifacts"][0]["download_url"].endswith("secondary_control.dxf")

        # 4. Civil advanced continuous/curved/seismic + Word thesis artifact download
        r_cont = client.post("/api/v1/civil/calc", json={"mode": "continuous_superstructure", "params": {"spans_m": [30, 30, 30]}})
        assert r_cont.status_code == 200, r_cont.text
        r_seis = client.post("/api/v1/civil/calc", json={"mode": "seismic_e1_e2", "params": {"pga_e2_g": 0.2}})
        assert r_seis.status_code == 200, r_seis.text
        r_docx = client.post("/api/v1/civil/calc", json={"mode": "thesis_docx", "params": {"preset": "wenchang"}})
        assert r_docx.status_code == 200, r_docx.text
        docx_art = r_docx.json()["artifacts"][0]
        assert client.get(docx_art["download_url"]).status_code == 200

        # 5. Environmental WWTP yard piping, valve vault & storm routing + HVAC axonometric
        r_yard = client.post("/api/v1/env/generate", json={"mode": "yard_piping", "stem": "yard_plan"})
        assert r_yard.status_code == 200, r_yard.text
        assert r_yard.json()["scene"] is not None and r_yard.json()["artifacts"]

        r_storm = client.post("/api/v1/tasks/generate", json={"domain": "environmental_wwtp", "wwtp_mode": "storm_routing", "spec": {}})
        assert r_storm.status_code == 200, r_storm.text
        assert "basins" in r_storm.json() and "peak_inflow_m3_s" in r_storm.json()

        r_hvac = client.post("/api/v1/hvac/generate", json={"mode": "axonometric", "riser_count": 2, "floors": 3})
        assert r_hvac.status_code == 200, r_hvac.text
        assert r_hvac.json()["scene"] is not None and r_hvac.json()["hvac_audit"]["passed"] is True

        # 6. Redline PDF auto-closeout + Opensource dual-engine vector PDF delivery acceptance
        red_pdf = _make_redline_pdf(ws / "review_redline.pdf")
        r_red = client.post(
            "/api/v1/tasks/redline-closeout",
            json={"dxf_path": str(dxf_p), "redline_pdf_path": str(red_pdf), "auto_execute": True},
        )
        assert r_red.status_code == 200, r_red.text
        red_data = r_red.json()
        assert red_data["executed_count"] >= 1
        assert red_data["scene"] is not None
        assert red_data["vector_diff"] is not None
        assert any(a["name"].endswith(".pdf") and "download_url" in a for a in red_data["artifacts"])

        r_acc = client.post(
            "/api/v1/tasks/acceptance",
            json={
                "dxf_path": str(dxf_p),
                "tier": "delivery",
                "driver_preference": "opensource",
                "ctb_path": "gb-standard.ctb",
            },
        )
        assert r_acc.status_code == 200, r_acc.text
        acc_data = r_acc.json()
        formal_chk = next(c for c in acc_data["checks"] if c["id"] == "formal_dwg_pdf_delivery")
        assert formal_chk["evidence"]["checks"]["pdf_independent_replot_compare"]["status"] == "passed"
        if formal_chk["evidence"]["bound_files"].get("delivered_dwg") is not None:
            assert formal_chk["status"] == "passed"
        else:
            assert formal_chk["status"] == "pending_confirmation"
    finally:
        app.state.job_manager.shutdown()
