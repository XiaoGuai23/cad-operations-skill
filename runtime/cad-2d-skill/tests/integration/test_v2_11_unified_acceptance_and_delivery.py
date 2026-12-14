"""End-to-end tests for Unified Tiered Acceptance, Public Regression Cases, and Formal DWG/PDF Delivery Evidence."""

from __future__ import annotations

import hashlib
from io import BytesIO
import json
from pathlib import Path
import re

import ezdxf
from fastapi.testclient import TestClient
from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen import canvas

from cad_skill_core.autocad.executor import _ProcessOutcome
from cad_skill_core.autocad.models import ExecutableIdentity
from cad_skill_core.cad_drivers import (
    ALL_FORMAL_DELIVERY_CHECKS,
    NativeCADInstallation,
    compare_pdf_pages_independent,
    run_formal_delivery_verification,
    verify_delivery_evidence_freshness,
)
from cad_skill_core.cad_drivers.delivery_evidence import (
    EDITABILITY_PROBE_SENTINEL,
    PLOT_CONVERT_SENTINEL,
    REOPEN_AUDIT_SENTINEL,
    REPLOT_VERIFY_SENTINEL,
)
from cad_skill_core.cad_drivers.native_ops import _DXFOUT_SENTINEL
from cad_skill_core.cli import main as cli_main
from cad_skill_core.inspection import (
    UNIFIED_ACCEPTANCE_SCHEMA,
    run_unified_acceptance,
    verify_acceptance_report_freshness,
)
from cad_skill_core.mcp import create_mcp_http_app
from cad_skill_core.mcp.registry import list_mcp_tools
from cad_skill_core.mcp.protocol import MCPDispatcher
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox
from cad_skill_core.revision.common import sha256_file
from cad_skill_core.mcp.registry import TOOLS


def _make_vector_pdf_page(width_pt: float, height_pt: float, title: str, extra_line: bool = False) -> bytes:
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=(width_pt, height_pt))
    c.setLineWidth(1.2)
    c.rect(20, 20, width_pt - 40, height_pt - 40)
    c.circle(width_pt * 0.5, height_pt * 0.5, 36, stroke=1, fill=0)
    if extra_line:
        c.line(20, 20, width_pt - 20, height_pt - 20)
    c.setFont("Helvetica", 12)
    c.drawString(36, height_pt - 42, title)
    c.showPage()
    c.save()
    return buf.getvalue()


def _build_multi_sheet_dxf(path: Path) -> Path:
    doc = ezdxf.new("R2018", setup=True)
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    doc.layers.add("OUTLINE", color=7)
    doc.layers.add("DIM", color=3)
    doc.layouts.new("Sheet_01")
    doc.layouts.new("Sheet_02")

    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (120, 0), (120, 80), (0, 80)], close=True, dxfattribs={"layer": "OUTLINE"})
    msp.add_circle((60, 40), 15.0, dxfattribs={"layer": "OUTLINE"})
    dim = msp.add_linear_dim(base=(60, -12), p1=(0, 0), p2=(120, 0),
                             override={"dimlfac": 1}, dxfattribs={"layer": "DIM"})
    dim.render()
    doc.saveas(path)
    return path


def _fake_autocad_2023(tmp_path: Path) -> NativeCADInstallation:
    root = tmp_path / "fake_autocad_2023"
    root.mkdir(parents=True, exist_ok=True)
    acad_exe = root / "acad.exe"
    console_exe = root / "accoreconsole.exe"
    acad_exe.write_bytes(b"FAKE_ACAD_2023_PRIMARY")
    console_exe.write_bytes(b"FAKE_ACCORECONSOLE_2023")

    def mk_id(p: Path) -> ExecutableIdentity:
        st = p.stat()
        return ExecutableIdentity(
            p.resolve(),
            st.st_dev,
            st.st_ino,
            st.st_size,
            st.st_mtime_ns,
            hashlib.sha256(p.read_bytes()).hexdigest(),
            'CN="Autodesk, Inc."',
            "AUTOCAD2023THUMB",
        )

    return NativeCADInstallation(
        driver_id="autocad",
        vendor="autodesk",
        product_name="Autodesk AutoCAD 2023",
        version="2023",
        release_code="R24.2",
        root_dir=root,
        primary_exe=acad_exe,
        console_exe=console_exe,
        fonts_dir=None,
        primary_identity=mk_id(acad_exe),
        console_identity=mk_id(console_exe),
        trusted=True,
    )


def test_delivery_without_native_execution_still_requires_all_evidence(tmp_path, capsys):
    drawing = _build_multi_sheet_dxf(tmp_path / "drawing.dxf")
    rc = cli_main(["acceptance", str(drawing), "--tier", "delivery", "--no-native", "--fail-on-pending", "--json"])
    report = json.loads(capsys.readouterr().out)
    formal = report["checks_by_id"]["formal_dwg_pdf_delivery"]
    assert (rc, report["status"], formal["required_for_tier"]) == (1, "pending_confirmation", True)
    assert set(formal["missing_evidence"]) == set(ALL_FORMAL_DELIVERY_CHECKS)
    assert formal["evidence"]["skipped_in_light_tier"] is False


def test_revision_requires_the_bound_baseline_after_archival(tmp_path):
    source = _build_multi_sheet_dxf(tmp_path / "original.dxf")
    output = tmp_path / "drawing.dxf"
    before_sha = sha256_file(source)
    updated = ezdxf.readfile(source)
    hole = updated.modelspace().query("CIRCLE").first
    hole.dxf.radius += 1
    updated.saveas(output)
    (tmp_path / "revision-report.json").write_text(json.dumps({
        "source_path": str(source), "baseline_sha256": before_sha,
        "output_path": str(output), "output_sha256": sha256_file(output),
        "preservation": {"changed_handles": [hole.dxf.handle]},
    }), encoding="utf-8")
    archived = source.rename(tmp_path / "archived.dxf")
    missing = run_unified_acceptance(output)
    scope = missing["checks_by_id"]["modification_scope_untouched"]
    assert (missing["status"], scope["required_for_tier"], scope["applicable"]) == ("pending_confirmation", True, True)
    assert "baseline_dxf" in scope["missing_evidence"]
    # Supplying the original bytes at a new path recovers the authorized comparison.
    recovered = run_unified_acceptance(output, baseline_dxf=archived)
    assert recovered["checks_by_id"]["modification_scope_untouched"]["status"] == "passed"
    # A different drawing in the old location cannot stand in for the recorded baseline.
    source.write_bytes(output.read_bytes())
    mismatch = run_unified_acceptance(output)
    assert mismatch["status"] == "failed"
    assert mismatch["checks_by_id"]["modification_scope_untouched"]["status"] == "failed"


def test_unified_acceptance_consistent_across_cli_mcp_http_and_studio(tmp_path, capsys):
    # Preserve strict full tool contract
    assert len(list_mcp_tools()) == len(TOOLS)

    ws = tmp_path / "ws"
    ws.mkdir()
    dxf_path = _build_multi_sheet_dxf(ws / "part.dxf")

    # Add a comment ledger with a manual visual check so comment_ledger_verification is `pending_confirmation`
    circle_handle = str(next(iter(ezdxf.readfile(dxf_path).modelspace().query("CIRCLE"))).dxf.handle)
    ledger_path = ws / "part.comments.json"
    ledger_path.write_text(
        json.dumps(
            {
                "schema": "cad-comment-ledger/v1",
                "drawing_sha256": sha256_file(dxf_path),
                "units": "mm",
                "tolerance": 1e-4,
                "padding": 4.0,
                "comments": [
                    {
                        "id": "C-101",
                        "text": "中心孔保持半径15并人工确认图面线宽对比",
                        "source": {"reviewer": "qa"},
                        "targets": [{"handle": circle_handle}],
                        "checks": [
                            {
                                "type": "property",
                                "target": {"handle": circle_handle},
                                "attribute": "radius",
                                "value": 15.0,
                            }
                        ],
                        "manual_checks": ["人工确认打印线宽层次"],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 1. Python unified acceptance (`light`)
    py_acc = run_unified_acceptance(dxf_path, tier="light")
    assert py_acc["schema"] == UNIFIED_ACCEPTANCE_SCHEMA
    assert py_acc["status"] == "pending_confirmation"
    assert py_acc["checks_by_id"]["geometry_and_dimension_truth"]["status"] == "passed"
    assert py_acc["checks_by_id"]["comment_ledger_verification"]["status"] == "pending_confirmation"
    assert "manual_review:C-101:人工确认打印线宽层次" in py_acc["summary"]["missing_evidence"]
    assert py_acc["checks_by_id"]["formal_dwg_pdf_delivery"]["status"] == "pending_confirmation"

    # 2. CLI `cad-skill acceptance` produces the exact same statuses and missing_evidence
    capsys.readouterr()
    rc_light = cli_main(["acceptance", str(dxf_path), "--tier", "light", "--json"])
    assert rc_light == 0
    cli_acc = json.loads(capsys.readouterr().out)
    assert cli_acc["status"] == py_acc["status"]
    assert cli_acc["summary"]["missing_evidence"] == py_acc["summary"]["missing_evidence"]

    # With `--fail-on-pending`, pending_confirmation returns non-zero exit code 1
    rc_strict = cli_main(["acceptance", str(dxf_path), "--tier", "light", "--fail-on-pending", "--json"])
    capsys.readouterr()
    assert rc_strict == 1

    # 3. MCP Dispatcher + HTTP + Studio UI all return the exact same acceptance report
    sandbox = MCPWorkspaceSandbox(ws)
    dispatcher = MCPDispatcher(sandbox)
    mcp_resp = dispatcher.handle_payload(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "cad_score_drawing",
                "arguments": {
                    "dxf_path": str(dxf_path),
                    "include_unified_acceptance": True,
                    "acceptance_tier": "light",
                },
            },
        }
    )
    mcp_acc = mcp_resp["result"]["structuredContent"]["unified_acceptance"]
    assert mcp_acc["status"] == py_acc["status"]
    assert mcp_acc["summary"]["missing_evidence"] == py_acc["summary"]["missing_evidence"]

    app = create_mcp_http_app(ws)
    client = TestClient(app)
    try:
        studio_html = client.get("/studio").text
        assert "btnUnifiedAcceptance2D" in studio_html
        assert "统一分级验收报告" in studio_html

        http_resp = client.post(
            "/api/v1/tasks/acceptance",
            json={"dxf_path": str(dxf_path), "tier": "light"},
        )
        assert http_resp.status_code == 200
        http_acc = http_resp.json()
        assert http_acc["status"] == py_acc["status"]
        assert http_acc["summary"]["missing_evidence"] == py_acc["summary"]["missing_evidence"]

        # Generate a mechanical drawing task and read `cad://tasks/{task_id}/acceptance` + GET `/api/v1/tasks/{task_id}/acceptance`
        gen = client.post(
            "/api/v1/tasks/generate",
            json={
                "domain": "mechanical_2d",
                "markdown_brief": "画个304不锈钢连接法兰，外径140内孔48厚18，在102的节圆上均布4个14的螺栓孔",
            },
        )
        assert gen.status_code == 200
        gen_data = gen.json()
        assert gen_data["unified_acceptance"]["status"] == "passed"
        task_id = gen_data["task_id"]

        task_acc = client.get(f"/api/v1/tasks/{task_id}/acceptance")
        assert task_acc.status_code == 200
        assert task_acc.json()["status"] == "passed"

        res_read = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "resources/read",
                "params": {"uri": f"cad://tasks/{task_id}/acceptance"},
            },
        )
        assert res_read.status_code == 200
        res_acc = json.loads(res_read.json()["result"]["contents"][0]["text"])
        assert res_acc["status"] == "passed"
    finally:
        app.state.job_manager.shutdown()


def test_public_reproducible_regression_cases_and_issue_precipitation(tmp_path, capsys):
    repo_root = Path(__file__).resolve().parents[4]
    public_dir = repo_root / "examples" / "public-regressions"
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "public_regressions_runner",
        public_dir / "build_and_verify_cases.py",
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    results = mod.verify_all_public_cases(public_dir)
    assert len(results) == 3
    by_id = {r["case_id"]: r for r in results}

    # Case 01: Fake dimension text override vs actual geometry & cross-drawing mismatch
    c1 = by_id["case-01-fake-dim-wrong-geometry"]
    assert c1["passed"] is True
    assert "geometry_and_dimension_truth" in c1["actual_failed_checks"]
    assert "cross_drawing_set_consistency" in c1["actual_failed_checks"]
    assert c1["fixed_passed"] is True

    # Case 02: Local modification collateral entity damage
    c2 = by_id["case-02-collateral-entity-damage"]
    assert c2["passed"] is True
    assert "modification_scope_untouched" in c2["actual_failed_checks"]
    assert c2["fixed_passed"] is True

    # Case 03: Drawing edited after acceptance/comment-ledger sign-off (stale hash invalidation)
    c3 = by_id["case-03-stale-acceptance-after-edit"]
    assert c3["passed"] is True
    assert "artifact_hash_freshness" in c3["actual_failed_checks"]
    assert "comment_ledger_verification" in c3["actual_failed_checks"]
    assert c3["fixed_passed"] is True

    # Also test automatic issue precipitation via CLI `--record-regression-dir`
    bad_dxf = public_dir / "case-01-fake-dim-wrong-geometry" / "inputs" / "faulty_plate.dxf"
    precip_dir = tmp_path / "precipitated"
    capsys.readouterr()
    rc = cli_main(
        [
            "acceptance",
            str(bad_dxf),
            "--tier",
            "light",
            "--record-regression-dir",
            str(precip_dir),
            "--case-id",
            "auto-captured-tamper",
            "--json",
        ]
    )
    assert rc == 1
    out_json = json.loads(capsys.readouterr().out)
    assert out_json["exported_regression_bundle"]["passed"] is True
    assert (precip_dir / "auto-captured-tamper" / "check-report.json").is_file()


def test_formal_dwg_and_multipage_pdf_delivery_evidence_chain_on_autocad_2023(tmp_path, monkeypatch):
    acad_inst = _fake_autocad_2023(tmp_path)
    monkeypatch.setattr(
        "cad_skill_core.cad_drivers.delivery_evidence.select_preferred_installation",
        lambda **_kw: (acad_inst, "mock autocad 2023", None),
    )
    monkeypatch.setattr(
        "cad_skill_core.cad_drivers.delivery_evidence._minimal_driver_env",
        lambda stage, _inst: {"PATH": "/usr/bin:/bin", "TEMP": str(stage), "TMP": str(stage)},
    )

    src_dxf = _build_multi_sheet_dxf(tmp_path / "multi_sheet.dxf")

    tamper_replot_page_2 = {"enabled": False}

    def fake_accoreconsole(argv, *, cwd, env, timeout_seconds, stdout_path, stderr_path, **_kw):
        assert "accoreconsole.exe" in argv[0]
        scr_path = Path(argv[argv.index("/s") + 1])
        scr = scr_path.read_text(encoding="ascii")

        _mock_r2018_hdr = (
            b"AC1032\x00\x00\x00\x00\x00\x00\x00"
            + (32).to_bytes(4, "little")
            + b"\x00\x00"
            + (30).to_bytes(2, "little")
        )
        if "drawing.dwg" in scr and PLOT_CONVERT_SENTINEL in scr:
            (cwd / "drawing.dwg").write_bytes(_mock_r2018_hdr + b"PRIMARY_DELIVERED_DWG_PAYLOAD_2023" + bytes(256))
            stdout_path.write_text(f"Total errors found 0\n{PLOT_CONVERT_SENTINEL}\n", encoding="utf-8")
        elif REOPEN_AUDIT_SENTINEL in scr:
            stdout_path.write_text(f"Auditing Header\nTotal errors found 0\n{REOPEN_AUDIT_SENTINEL}\n", encoding="utf-8")
        elif EDITABILITY_PROBE_SENTINEL in scr:
            # Simulate AutoCAD `_.MOVE _All 0,0,0 10,0,0` + `SAVEAS` + `DXFOUT` on disposable copy
            (cwd / "probed_edited.dwg").write_bytes(_mock_r2018_hdr + b"PROBED_EDITED_COPY" + bytes(256))
            pdoc = ezdxf.readfile(src_dxf)
            for ent in pdoc.modelspace():
                if ent.is_alive:
                    ent.translate(10.0, 0.0, 0.0)
            pdoc.saveas(cwd / "probed_edited.dxf")
            stdout_path.write_text(f"Total errors found 0\n{EDITABILITY_PROBE_SENTINEL}\n", encoding="utf-8")
        elif _DXFOUT_SENTINEL in scr:
            # Lossless readback DXF
            (cwd / "readback.dxf").write_bytes(src_dxf.read_bytes())
            stdout_path.write_text(f"Total errors found 0\n{_DXFOUT_SENTINEL}\n", encoding="utf-8")
        elif "_.-PLOT" in scr:
            is_replot = REPLOT_VERIFY_SENTINEL in scr
            sentinel = REPLOT_VERIFY_SENTINEL if is_replot else PLOT_CONVERT_SENTINEL
            for m in re.finditer(r"DWG To PDF\.pc3\n_Yes\n(page_\d+\.pdf)", scr):
                pname = m.group(1)
                pidx = int(pname.split("_")[1].split(".")[0])
                tamper_here = is_replot and tamper_replot_page_2["enabled"] and pidx == 1
                title = f"Sheet-{pidx + 1}-TAMPERED" if tamper_here else f"Sheet-{pidx + 1}"
                pdf_bytes = _make_vector_pdf_page(841.89, 595.28, title, extra_line=tamper_here)
                (cwd / pname).write_bytes(pdf_bytes)
            stdout_path.write_text(f"Total errors found 0\n{sentinel}\n", encoding="utf-8")
        else:
            raise AssertionError(f"unexpected script:\n{scr}")
        stderr_path.write_text("", encoding="utf-8")
        return _ProcessOutcome(0, False)

    monkeypatch.setattr("cad_skill_core.autocad.executor._run_process", fake_accoreconsole)

    # 1. Full `delivery` tier unified acceptance across 3 explicit layouts (`Model`, `Sheet_01`, `Sheet_02` = 3 pages)
    out_dir = tmp_path / "formal_out"
    acc_ok = run_unified_acceptance(
        src_dxf,
        tier="delivery",
        plot_layouts=["Model", "Sheet_01", "Sheet_02"],
        driver_preference="autocad",
        output_report_path=out_dir / "acceptance-report.json",
    )
    assert acc_ok["status"] == "passed"
    assert acc_ok["summary"]["missing_evidence"] == []
    deliv_ev = acc_ok["checks_by_id"]["formal_dwg_pdf_delivery"]["evidence"]
    assert deliv_ev["status"] == "passed"
    assert deliv_ev["driver"]["product_name"] == "Autodesk AutoCAD 2023"
    assert deliv_ev["bound_files"]["delivered_pdf"]["page_count"] == 3
    for cid in ALL_FORMAL_DELIVERY_CHECKS:
        assert deliv_ev["checks"][cid]["status"] == "passed"

    cached_report = out_dir / "delivery-evidence.json"
    def reuse_cached_evidence(path):
        return run_unified_acceptance(src_dxf, tier="delivery", delivery_evidence_path=path, run_native_delivery=False)

    assert reuse_cached_evidence(cached_report)["status"] == "passed"
    wrong_page = json.loads(cached_report.read_text(encoding="utf-8"))
    compared = wrong_page["checks"]["pdf_independent_replot_compare"]["comparison"]
    compared["pages"][1]["status"] = "failed"
    invalid_page = out_dir / "invalid-page.json"
    invalid_page.write_text(json.dumps(wrong_page), encoding="utf-8")
    assert reuse_cached_evidence(invalid_page)["status"] == "failed"
    incomplete = json.loads(cached_report.read_text(encoding="utf-8"))
    incomplete["checks"].pop("dwg_reopen_audit")
    incomplete_path = out_dir / "incomplete.json"
    incomplete_path.write_text(json.dumps(incomplete), encoding="utf-8")
    assert reuse_cached_evidence(incomplete_path)["status"] == "failed"

    # Verify published DWG SHA-256 was untouched by the disposable editability probe
    pub_dwg_path = Path(deliv_ev["bound_files"]["delivered_dwg"]["path"])
    assert sha256_file(pub_dwg_path) == deliv_ev["bound_files"]["delivered_dwg"]["sha256"]
    assert b"PRIMARY_DELIVERED_DWG_PAYLOAD_2023" in pub_dwg_path.read_bytes()

    # 2. Tamper page 2 during independent re-plot -> `pdf_independent_replot_compare` MUST fail!
    tamper_replot_page_2["enabled"] = True
    bad_pdf_ev = run_formal_delivery_verification(
        src_dxf,
        output_dir=tmp_path / "formal_bad_pdf",
        plot_layouts=["Model", "Sheet_01", "Sheet_02"],
        driver_preference="autocad",
    )
    assert bad_pdf_ev["status"] == "failed"
    assert bad_pdf_ev["checks"]["pdf_independent_replot_compare"]["status"] == "failed"
    page_2_rep = bad_pdf_ev["checks"]["pdf_independent_replot_compare"]["comparison"]["pages"][1]
    assert page_2_rep["page_number"] == 2
    assert page_2_rep["status"] == "failed"
    assert "PDF_PAGE_TEXT_MISMATCH" in page_2_rep["issues"]

    # 3. Mutating delivered PDF after `delivery-evidence.json` & `acceptance-report.json` were issued invalidates freshness!
    pub_pdf_path = Path(deliv_ev["bound_files"]["delivered_pdf"]["path"])
    intact_pdf = pub_pdf_path.read_bytes()
    assert verify_acceptance_report_freshness(out_dir / "acceptance-report.json")["fresh"]
    writer = PdfWriter()
    for p in PdfReader(pub_pdf_path).pages:
        writer.add_page(p)
    writer.add_blank_page(width=595, height=420)
    with pub_pdf_path.open("wb") as f:
        writer.write(f)

    fresh_deliv = verify_delivery_evidence_freshness(out_dir / "delivery-evidence.json")
    assert fresh_deliv["fresh"] is False
    assert any("delivered_pdf:sha256_mismatch" in m for m in fresh_deliv["mismatches"])

    # Re-checking unified acceptance on `src_dxf` using that mutated delivery-evidence.json fails immediately!
    acc_stale_deliv = run_unified_acceptance(
        src_dxf,
        tier="delivery",
        delivery_evidence_path=out_dir / "delivery-evidence.json",
        run_native_delivery=False,
        supersede_stale_acceptance=True,
    )
    assert acc_stale_deliv["status"] == "failed"
    assert acc_stale_deliv["checks_by_id"]["formal_dwg_pdf_delivery"]["status"] == "failed"

    stale = verify_acceptance_report_freshness(out_dir / "acceptance-report.json")
    assert not stale["fresh"] and "delivery_evidence:delivered_pdf:sha256_mismatch" in stale["mismatches"]
    # Restore this temporary fixture first to isolate a change to the source alone.
    pub_pdf_path.write_bytes(intact_pdf)
    fresh_before = verify_acceptance_report_freshness(out_dir / "acceptance-report.json")
    assert fresh_before["fresh"] is True
    mut_doc = ezdxf.readfile(src_dxf)
    mut_doc.modelspace().add_circle((10, 10), 2.0)
    mut_doc.saveas(src_dxf)
    fresh_after = verify_acceptance_report_freshness(out_dir / "acceptance-report.json")
    assert fresh_after["fresh"] is False
    assert any("target_dxf:sha256_changed" in m for m in fresh_after["mismatches"])


def test_compare_pdf_pages_independent_catches_page_count_size_and_blank_page(tmp_path):
    p1 = tmp_path / "a.pdf"
    p2 = tmp_path / "b.pdf"
    p1.write_bytes(_make_vector_pdf_page(595, 420, "A4-Sheet"))
    p2.write_bytes(_make_vector_pdf_page(595, 420, "A4-Sheet"))
    ok = compare_pdf_pages_independent(p1, p2)
    assert ok["status"] == "passed"

    # Blank page vs real page fails
    blank_pdf = tmp_path / "blank.pdf"
    w = PdfWriter()
    w.add_blank_page(width=595, height=420)
    with blank_pdf.open("wb") as f:
        w.write(f)
    bad = compare_pdf_pages_independent(blank_pdf, p2)
    assert bad["status"] == "failed"
    assert any(i["code"] == "PDF_BLANK_PAGE_DELIVERED" for i in bad["issues"])
