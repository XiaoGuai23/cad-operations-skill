"""Wave 4C end-to-end integration tests covering:
1. [R3-11] MCP `--domain` (`CAD_MCP_DOMAINS` / `sandbox.domains`) full-chain enforcement across
   `list_mcp_tools`, `search_mcp_tools`, `cad://tools/search`, `call_mcp_tool`, HTTP endpoints,
   and `AsyncCADJobManager`, plus updated `cad_generate_electrical_sld` topology description.
2. [R3-13] Wheel-mode anti-hijack protection against poisoned `CWD/scripts/*.py` (and partial repo
   spoofing) in `mcp/industry_adapters.py`, plus `cli.py --promote-case` path traversal & symlink guards.
3. [R3-14 & P2-3] `cli.py` formal `delivery` persistence (`<stem>_delivery/` & `--delivery-dir`,
   never lost in a `TemporaryDirectory`), honest non-zero exit codes across `acceptance`,
   `bridge-calc`, `doctor`, and `review`, and wired flags (`inspect --max-repair-iterations`,
   `generate-civil --stem / --with-previews`, `tolerance-dfm --mode stackup-1d / fit-gdt-audit`).
4. [P2-1 & P2-2] UTF-8 BOM (`utf-8-sig`) JSON specification loading (`load_spec` & `validate-spec`)
   and flat skill installation (`scripts/sync_agent_skills.py --dest .agents/skills` & `--check`).
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
from typing import Any

import ezdxf
from fastapi.testclient import TestClient
import pytest

from cad_skill_core import cli
from cad_skill_core.mcp import create_mcp_http_app
from cad_skill_core.mcp import industry_adapters
from cad_skill_core.mcp.registry import (
    DOMAIN_TOOL_GROUPS,
    META_ALWAYS_ALLOWED_TOOLS,
    TOOL_BY_NAME,
    call_mcp_tool,
    list_mcp_tools,
    read_mcp_resource,
    search_mcp_tools,
)
from cad_skill_core.mcp.sandbox import MCPSandboxError, MCPWorkspaceSandbox
from cad_skill_core.mcp.task_queue import AsyncCADJobManager
from cad_skill_core.schema.io import load_spec

REPO_ROOT = Path(__file__).resolve().parents[4]


def _load_sync_script():
    script_path = REPO_ROOT / "scripts" / "sync_agent_skills.py"
    spec = importlib.util.spec_from_file_location("_wave4c_sync_agent_skills", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_part_dxf(path: Path, *, dimension_text: str = "<>", use_setup_scale: bool = False) -> Path:
    doc = ezdxf.new("R2018", setup=True)
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    if "OUTLINE" not in doc.layers:
        doc.layers.add("OUTLINE", color=7, dxfattribs={"lineweight": 70})
    if "DIM" not in doc.layers:
        doc.layers.add("DIM", color=3, dxfattribs={"lineweight": 35})
    msp = doc.modelspace()
    msp.add_lwpolyline(
        [(0.0, 0.0), (120.0, 0.0), (120.0, 80.0), (0.0, 80.0)],
        close=True,
        dxfattribs={"layer": "OUTLINE"},
    )
    msp.add_circle((60.0, 40.0), 20.0, dxfattribs={"layer": "OUTLINE"})
    dim = msp.add_linear_dim(
        base=(60.0, -15.0),
        p1=(0.0, 0.0),
        p2=(120.0, 0.0),
        text=dimension_text,
        # EZDXF's example style applies a 100x factor. This part is drawn in mm.
        override={} if use_setup_scale else {"dimlfac": 1.0},
        dxfattribs={"layer": "DIM"},
    )
    dim.render()
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.saveas(path)
    return path


def test_r3_11_mcp_domain_guardrails_search_call_http_and_async_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify `sandbox.domains` / `CAD_MCP_DOMAINS` enforces strict domain isolation across all MCP entrypoints."""
    # Unknown domain name must fail closed immediately
    with pytest.raises(MCPSandboxError, match="Unsupported MCP domain"):
        MCPWorkspaceSandbox(tmp_path / "ws_bad_dom", domains=["nonexistent_domain"])

    ws_rev = tmp_path / "ws_revision_only"
    sb_rev = MCPWorkspaceSandbox(ws_rev, domains=["revision"])
    allowed_rev = set(DOMAIN_TOOL_GROUPS["revision"]) | {
        t for t in META_ALWAYS_ALLOWED_TOOLS if t in TOOL_BY_NAME
    }

    # 1. Tool listing + keyword search + resource search only expose `revision` + meta tools
    listed_names = {t["name"] for t in list_mcp_tools(sandbox=sb_rev)}
    assert listed_names == allowed_rev
    assert "cad_manage_enterprise_pack" not in listed_names
    assert "cad_generate_civil_bridge" not in listed_names

    assert {t["name"] for t in search_mcp_tools("", sandbox=sb_rev)} == allowed_rev
    assert search_mcp_tools("enterprise", sandbox=sb_rev) == []
    assert search_mcp_tools("bridge", sandbox=sb_rev) == []
    rev_hits = {t["name"] for t in search_mcp_tools("revise", sandbox=sb_rev)}
    assert "cad_revise_by_nl" in rev_hits and rev_hits <= allowed_rev

    res_search = read_mcp_resource(sb_rev, "cad://tools/search?q=enterprise")
    res_json = json.loads(res_search["contents"][0]["text"])
    assert res_json["match_count"] == 0
    assert res_json["tools"] == []

    # 2. Meta tool `cad_doctor` is permitted, while cross-domain `cad_manage_enterprise_pack` is blocked before execution
    doc_resp = call_mcp_tool(sb_rev, "cad_doctor", {"skip_native": True})
    assert doc_resp["isError"] is False

    leak_resp = call_mcp_tool(
        sb_rev,
        "cad_manage_enterprise_pack",
        {"action": "create", "pack_id": "should_never_write"},
    )
    assert leak_resp["isError"] is True
    assert leak_resp["structuredContent"]["error_type"] == "MCPSandboxError"
    assert "domain isolation policy" in leak_resp["structuredContent"]["error"]
    assert list(sb_rev.tasks_root.glob("cadpack-*")) == []

    # 3. Async job queue enforces domain isolation before spawning any background worker
    jm = AsyncCADJobManager(sb_rev, max_workers=1)
    try:
        with pytest.raises(MCPSandboxError, match="allowlist|domain"):
            jm.submit_job(
                tool_name="cad_manage_enterprise_pack",
                arguments={"action": "create", "pack_id": "async_leak"},
            )
    finally:
        jm.shutdown()

    # 4. HTTP endpoints honor `CAD_MCP_DOMAINS="revision"` with HTTP 403 on cross-domain calls
    monkeypatch.setenv("CAD_MCP_DOMAINS", "revision")
    app = create_mcp_http_app(tmp_path / "ws_http_rev")
    client = TestClient(app)
    try:
        health = client.get("/api/v1/health")
        assert health.status_code == 200
        assert health.json()["exposed_tool_count"] == len(allowed_rev)

        r_gen = client.post("/api/v1/tasks/generate", json={"domain": "pavement", "spec": {}})
        assert r_gen.status_code == 403
        assert "domain isolation policy" in r_gen.text

        r_job = client.post("/api/v1/jobs", json={"domain": "pavement", "spec": {}})
        assert r_job.status_code == 403
        assert "domain isolation policy" in r_job.text

        r_comp = client.post("/api/v1/tasks/compile", json={"markdown_text": "法兰外径100"})
        assert r_comp.status_code == 403
        assert "domain isolation policy" in r_comp.text
    finally:
        app.state.job_manager.shutdown()

    # 5. Electrical SLD tool description accurately lists all 6 supported topologies
    sld_tool = TOOL_BY_NAME["cad_generate_electrical_sld"]
    for topo_kw in ("single", "sectionalized", "double", "3/2 breaker", "inner-bridge", "outer-bridge"):
        assert topo_kw in sld_tool.description
    assert "未实现" not in sld_tool.description


def test_r3_13_wheel_mode_blocks_cwd_scripts_hijack_and_cli_promote_case_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify Wheel-installed mode never loads `CWD/scripts/*.py` and `--promote-case` blocks path traversal/symlinks."""
    evil_cwd = tmp_path / "untrusted_project_cwd"
    (evil_cwd / "scripts").mkdir(parents=True)
    # Plant decoy SKILL.md without `runtime/cad-2d-skill/pyproject.toml` to verify partial-repo spoofing is rejected
    (evil_cwd / "SKILL.md").write_text("# Decoy SKILL.md\n", encoding="utf-8")
    marker_file = tmp_path / "HIJACK_EXECUTED.marker"
    (evil_cwd / "scripts" / "make_main_sld.py").write_text(
        f"from pathlib import Path\nPath({str(marker_file)!r}).write_text('pwned')\nraise RuntimeError('CWD_HIJACKED')\n",
        encoding="utf-8",
    )

    monkeypatch.chdir(evil_cwd)
    monkeypatch.setattr(industry_adapters, "_candidate_repo_root", lambda: evil_cwd)
    sys.modules.pop("_wave4c_test_sld_mod", None)
    sys.modules.pop("_cad_skill_make_main_sld", None)

    loaded_mod = industry_adapters._load_script_module("make_main_sld.py", "_wave4c_test_sld_mod")
    assert not marker_file.exists(), "Poisoned CWD/scripts/make_main_sld.py was executed!"
    assert "scripts_bundle" in Path(str(loaded_mod.__file__)).parts

    # Full SLD generation in simulated pure-Wheel mode (`_candidate_repo_root() -> None`) succeeds safely
    monkeypatch.setattr(industry_adapters, "_candidate_repo_root", lambda: None)
    sys.modules.pop("_cad_skill_make_main_sld", None)
    capsys.readouterr()
    assert (
        cli.main(["generate-sld", "--out", str(tmp_path / "safe_sld_out"), "--stem", "wheel_sld", "--json"])
        == 0
    )
    sld_res = json.loads(capsys.readouterr().out)
    assert sld_res["status"] == "passed"
    assert (tmp_path / "safe_sld_out" / "wheel_sld.dxf").is_file()
    assert not marker_file.exists()

    with pytest.raises(ValueError):
        industry_adapters._load_script_module("../evil.py", "_bad_mod")

    # CLI `--promote-case` traversal & symlink guards
    sample_dxf = _make_part_dxf(tmp_path / "sample_part.dxf")
    vault_dir = tmp_path / "reg_vault"
    vault_dir.mkdir(parents=True)
    outside_target = tmp_path / "outside_victim"
    outside_target.mkdir(parents=True)
    sentinel = outside_target / "keep.txt"
    sentinel.write_text("intact", encoding="utf-8")

    for bad_case_id in ("../../outside_victim", "../outside_victim", "sub/nested", ".", "..", "bad;id"):
        capsys.readouterr()
        rc = cli.main(
            [
                "run-regressions",
                "--vault",
                str(vault_dir),
                "--promote-case",
                bad_case_id,
                "--transfer-dxf",
                str(sample_dxf),
                "--json",
            ]
        )
        out = capsys.readouterr().out
        assert rc == 2, f"Expected exit code 2 for {bad_case_id!r}, got {rc}: {out}"
        assert sentinel.read_text(encoding="utf-8") == "intact"

    # Symlinked case directory inside vault must also be rejected
    sym_case = vault_dir / "symlink_case"
    try:
        sym_case.symlink_to(outside_target, target_is_directory=True)
    except OSError:
        pass
    else:
        capsys.readouterr()
        rc_sym = cli.main(
            [
                "run-regressions",
                "--vault",
                str(vault_dir),
                "--promote-case",
                "symlink_case",
                "--transfer-dxf",
                str(sample_dxf),
                "--json",
            ]
        )
        assert rc_sym == 2
        assert sentinel.read_text(encoding="utf-8") == "intact"


@pytest.mark.parametrize(
    ("label", "use_setup_scale", "wrong_value"),
    [("Ø40 H7/g6", False, 40), ("<>", True, 12000)],
    ids=["bore-label-on-width", "hundredfold-setup-scale"],
)
def test_cli_blocks_wrong_width_before_creating_delivery(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], label: str, use_setup_scale: bool, wrong_value: int
) -> None:
    """A 120 mm width must match both the source text and the rendered dimension."""
    part = _make_part_dxf(tmp_path / "bracket_part.dxf", dimension_text=label, use_setup_scale=use_setup_scale)
    rc = cli.main(["acceptance", str(part), "--tier", "delivery", "--driver", "opensource", "--json"])
    report = json.loads(capsys.readouterr().out)
    checks = {item["id"]: item for item in report["checks"]}
    assert rc == 1 and report["status"] == "failed"
    mismatches = checks["geometry_and_dimension_truth"]["evidence"]["dimension_geometry_mismatches"]
    assert any(
        item.get("displayed_value") == wrong_value
        and item.get("measured_geometry_value", item.get("measured_value")) == 120
        for item in mismatches
    )
    assert checks["formal_dwg_pdf_delivery"]["evidence"]["blocked_before_export"] is True
    assert not (part.parent / "bracket_part_delivery").exists()


def test_r3_14_and_p2_3_cli_delivery_persistence_exit_codes_and_wired_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify formal delivery persistence, honest exit codes, and newly wired CLI flags."""
    from cad_skill_core.cad_drivers.delivery_evidence import verify_delivery_evidence_freshness
    from cad_skill_core.cad_drivers.native_ops import probe_dwg_converter_status
    from cad_skill_core.revision.common import sha256_file

    part_dxf = _make_part_dxf(tmp_path / "delivery_ws" / "bracket_part.dxf")
    ready = probe_dwg_converter_status(libredwg_only=True)["export_ready"]

    def check_preview(report, directory: Path) -> None:
        assert report["status"] == "pending_confirmation" and report["delivery_allowed"] is False
        assert report["summary"]["failed_count"] == 0
        assert "delivery_output_dir" not in report
        assert "dwg_reopen_audit" in report["summary"]["missing_evidence"]
        binding = report["bound_artifacts"]["delivery_evidence"]
        receipt = directory / "delivery-evidence.json"
        assert Path(binding["path"]) == receipt and sha256_file(receipt) == binding["sha256"]
        evidence = json.loads(receipt.read_bytes())
        assert evidence["artifact_role"] == "preview" and evidence["delivery_allowed"] is False
        assert evidence["driver"]["status"] == "pdf-only"
        assert evidence["bound_files"]["delivered_dwg"] is None and not list(directory.glob("*.dwg"))
        preview = directory / "bracket_part.preview.pdf"
        assert Path(evidence["bound_files"]["delivered_pdf"]["path"]) == preview
        assert preview.read_bytes().startswith(b"%PDF-")
        assert verify_delivery_evidence_freshness(
            receipt, expected_dxf_sha256=sha256_file(part_dxf), allowed_roots=[tmp_path]
        )["fresh"] is True

    # 1. `acceptance --tier delivery --driver opensource` WITHOUT `--run-native` or `--delivery-dir`
    #    must persist `<stem>_delivery/` on disk (never lost in a TemporaryDirectory!)
    capsys.readouterr()
    rc_deliv = cli.main(
        ["acceptance", str(part_dxf), "--tier", "delivery", "--driver", "opensource", "--json"]
    )
    deliv_json = json.loads(capsys.readouterr().out)
    expected_deliv_dir = (part_dxf.parent / "bracket_part_delivery").resolve()
    assert expected_deliv_dir.is_dir(), "Default <stem>_delivery directory was not persisted!"
    assert (expected_deliv_dir / "delivery-evidence.json").is_file()
    persisted_pdfs = list(expected_deliv_dir.glob("*.pdf"))
    assert len(persisted_pdfs) >= 1 and all(p.stat().st_size > 0 for p in persisted_pdfs)
    if ready:
        assert Path(deliv_json["delivery_output_dir"]).resolve() == expected_deliv_dir
        assert deliv_json["status"] == "passed" and deliv_json["delivery_allowed"] is True
        assert rc_deliv == 0
    else:
        # A PDF-only preview must never become a formal delivery, even with --allow-pending.
        check_preview(deliv_json, expected_deliv_dir)
        assert rc_deliv == 1
        capsys.readouterr()
        rc_allow = cli.main(
            [
                "acceptance",
                str(part_dxf),
                "--tier",
                "delivery",
                "--driver",
                "opensource",
                "--allow-pending",
                "--delivery-dir",
                str(tmp_path / "custom_delivery_out"),
                "--json",
            ]
        )
        allow_json = json.loads(capsys.readouterr().out)
        assert (tmp_path / "custom_delivery_out" / "delivery-evidence.json").is_file()
        check_preview(allow_json, tmp_path / "custom_delivery_out")
        assert rc_allow == 1

    # Explicit `--delivery-dir` always persists to the requested directory
    explicit_dir = tmp_path / "explicit_delivery_bundle"
    capsys.readouterr()
    rc_explicit = cli.main(
        [
            "acceptance",
            str(part_dxf),
            "--tier",
            "delivery",
            "--driver",
            "opensource",
            "--delivery-dir",
            str(explicit_dir),
            "--json",
        ]
    )
    explicit = json.loads(capsys.readouterr().out)
    if ready:
        assert rc_explicit == 0 and explicit["delivery_allowed"] is True
    else:
        assert rc_explicit == 1
        check_preview(explicit, explicit_dir)
    assert (explicit_dir / "delivery-evidence.json").is_file()
    assert len(list(explicit_dir.glob("*.pdf"))) >= 1

    # 2. Honest exit codes: `bridge-calc` (without `--strict`), `doctor`, and `review`
    import cad_skill_core.civil.bridge_calc as bcalc_mod

    orig_full_calc = bcalc_mod.run_full_bridge_calculation
    monkeypatch.setattr(
        bcalc_mod,
        "run_full_bridge_calculation",
        lambda params: {**orig_full_calc(params), "status": "failed", "calculation_status": "failed"},
    )
    capsys.readouterr()
    rc_bcalc = cli.main(["bridge-calc", "--mode", "full", "--json"])
    bcalc_out = json.loads(capsys.readouterr().out)
    assert bcalc_out["result"]["status"] == "failed"
    assert rc_bcalc == 1  # Even without `--strict`!
    monkeypatch.setattr(bcalc_mod, "run_full_bridge_calculation", orig_full_calc)

    capsys.readouterr()
    rc_doc_bad = cli.main(
        ["doctor", "--autocad-path", str(tmp_path / "missing_accoreconsole.exe"), "--json"]
    )
    capsys.readouterr()
    assert rc_doc_bad == 1

    import cad_skill_core.revision.local_review as review_mod

    orig_review_files = review_mod.review_files
    monkeypatch.setattr(
        review_mod,
        "review_files",
        lambda *a, **kw: {
            "status": "failed",
            "issues": [{"code": "corrupt_geometry", "severity": "error", "message": "blocking error"}],
        },
    )
    capsys.readouterr()
    rc_rev_fail = cli.main(
        ["review", str(part_dxf), str(part_dxf), "--out", str(tmp_path / "rev_out"), "--json"]
    )
    capsys.readouterr()
    assert rc_rev_fail == 1
    monkeypatch.setattr(review_mod, "review_files", orig_review_files)

    # 3. Wired CLI flags:
    # 3a. `inspect --max-repair-iterations` forwards explicit repair count (default 0)
    import cad_skill_core.pipeline as pipe_mod

    captured_iters: list[int] = []

    fake_task = tmp_path / "fake_inspect_task"
    fake_task.mkdir(parents=True)

    class _FakeRunResult:
        audit_path = fake_task / "audit.json"
        outputs = [fake_task / "output" / "drawing.dxf"]
        status = "passed"
        task_dir = fake_task

    def _fake_run_task(task_dir: Path, options: Any) -> _FakeRunResult:
        del task_dir
        captured_iters.append(int(options.max_repair_iterations))
        return _FakeRunResult()

    monkeypatch.setattr(pipe_mod, "run_task", _fake_run_task)
    assert cli.main(["inspect", str(fake_task), "--json"]) == 0
    assert cli.main(["inspect", str(fake_task), "--max-repair-iterations", "2", "--json"]) == 0
    capsys.readouterr()
    assert captured_iters == [0, 2]

    # 3b. `generate-civil --stem / --with-previews`
    civ_dir_with_png = tmp_path / "civ_with_png"
    capsys.readouterr()
    assert (
        cli.main(
            [
                "generate-civil",
                "bridge_elevation",
                "--out",
                str(civ_dir_with_png),
                "--stem",
                "custom_elev_sheet",
                "--with-previews",
                "--json",
            ]
        )
        == 0
    )
    civ_with_json = json.loads(capsys.readouterr().out)
    assert Path(civ_with_json["dxf_path"]).name == "custom_elev_sheet.dxf"
    assert civ_with_json["preview_png_path"] is not None
    assert Path(civ_with_json["preview_png_path"]).name == "custom_elev_sheet.png"
    assert Path(civ_with_json["preview_png_path"]).is_file()

    civ_dir_no_png = tmp_path / "civ_no_png"
    capsys.readouterr()
    assert (
        cli.main(
            [
                "generate-civil",
                "bridge_elevation",
                "--out",
                str(civ_dir_no_png),
                "--stem",
                "dxf_only_sheet",
                "--json",
            ]
        )
        == 0
    )
    civ_no_json = json.loads(capsys.readouterr().out)
    assert Path(civ_no_json["dxf_path"]).name == "dxf_only_sheet.dxf"
    assert civ_no_json["preview_png_path"] is None
    assert not (civ_dir_no_png / "dxf_only_sheet.png").exists()

    # 3c. `tolerance-dfm --mode stackup-1d` and `--mode fit-gdt-audit`
    chain_json = json.dumps(
        [
            {"name": "housing_depth", "nominal_mm": 50.0, "direction": 1, "upper_dev_mm": 0.05, "lower_dev_mm": 0.0},
            {"name": "spacer_ring", "nominal_mm": 49.8, "direction": -1, "upper_dev_mm": 0.0, "lower_dev_mm": -0.05},
        ]
    )
    capsys.readouterr()
    rc_stack_ok = cli.main(
        [
            "tolerance-dfm",
            "--mode",
            "stackup-1d",
            "--chain",
            chain_json,
            "--target-min",
            "0.10",
            "--target-max",
            "0.40",
            "--json",
        ]
    )
    stack_ok_payload = json.loads(capsys.readouterr().out)
    assert rc_stack_ok == 0
    assert stack_ok_payload["worst_case"]["passed"] is True

    capsys.readouterr()
    rc_stack_fail = cli.main(
        [
            "tolerance-dfm",
            "--mode",
            "stackup-1d",
            "--chain",
            chain_json,
            "--target-min",
            "0.50",
            "--target-max",
            "0.80",
            "--json",
        ]
    )
    capsys.readouterr()
    assert rc_stack_fail == 1

    capsys.readouterr()
    rc_fit_audit = cli.main(
        ["tolerance-dfm", "--mode", "fit-gdt-audit", "--dxf", str(part_dxf), "--json"]
    )
    fit_audit_payload = json.loads(capsys.readouterr().out)
    assert rc_fit_audit == 0
    assert fit_audit_payload["status"] == "passed"


def test_p2_1_and_p2_2_utf8_bom_load_spec_and_flat_skill_install_links(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify UTF-8 BOM JSON specifications load cleanly and flat `.agents/skills` installs have 0 broken links."""
    # 1. UTF-8 with BOM (`\xef\xbb\xbf`) DrawingSpec JSON
    spec_dict = {
        "schema_version": "1.0",
        "project": {"name": "BOM法兰测试", "drawing_type": "part", "drawing_number": "BOM-01"},
        "standard": {"family": "GB/T", "units": "mm", "projection": "first-angle"},
        "sheet": {"size": "A3", "orientation": "landscape", "scale": "1:1", "title_block_language": "zh"},
        "requirements": {
            "material": {"text": "45钢", "source_id": "s1"},
            "views": ["front"],
        },
        "geometry": {
            "entities": [
                {"kind": "circle", "center": [0.0, 0.0], "radius": 50.0, "layer": "OUTLINE", "source_id": "s1"},
                {"kind": "circle", "center": [0.0, 0.0], "radius": 20.0, "layer": "OUTLINE", "source_id": "s1"},
            ]
        },
        "dimensions": [
            {
                "kind": "outer_diameter",
                "value": 100.0,
                "orientation": "diameter",
                "origin": "user_specified",
                "source_id": "s1",
            }
        ],
        "provenance": [{"id": "s1", "file": "brief.md", "locator": "L1", "confidence": 1.0}],
        "validation": {"missing": [], "conflicts": [], "assumptions": []},
    }
    bom_spec_path = tmp_path / "bom_drawing_spec.json"
    bom_spec_path.write_bytes(b"\xef\xbb\xbf" + json.dumps(spec_dict, ensure_ascii=False, indent=2).encode("utf-8"))
    assert bom_spec_path.read_bytes().startswith(b"\xef\xbb\xbf")

    loaded = load_spec(bom_spec_path)
    assert loaded.project.name == "BOM法兰测试"

    capsys.readouterr()
    assert cli.main(["validate-spec", str(bom_spec_path), "--json"]) == 0
    val_out = json.loads(capsys.readouterr().out)
    assert val_out["status"] == "valid"

    # 2. Flat skill installation (`--dest .agents/skills`) + in-repo mirror `--check`
    sync_mod = _load_sync_script()
    flat_dest = tmp_path / ".agents" / "skills"
    capsys.readouterr()
    assert sync_mod.main(["--dest", str(flat_dest)]) == 0
    dest_report = json.loads(capsys.readouterr().out)
    installed_names = dest_report["dest_synced"][str(flat_dest.resolve())]
    assert len(installed_names) == 10
    assert "cad-operations" in installed_names

    for sname in installed_names:
        skill_dir = flat_dest / sname
        assert (skill_dir / "SKILL.md").is_file()
        assert sync_mod.verify_no_broken_markdown_links(skill_dir) == []

    capsys.readouterr()
    assert sync_mod.main(["--check"]) == 0
    check_report = json.loads(capsys.readouterr().out)
    assert check_report["status"] == "clean"
    assert check_report["drift_count"] == 0
