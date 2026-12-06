"""Integration tests for v2.14 competitive upgrades (Opus 5.5 review roadmap):

1. Root packaging (`pyproject.toml`, `cad-skill` entrypoint), `.github/repo-metadata.json`,
   and modular 5-discipline companion skills (`SKILL.md` router + 5 sub-skills).
2. Conditional batch revision (`modify_where`) with `compare_untouched` protection,
   automatic `.cad-checkpoints` snapshots, `oplog.jsonl` audit trail, and SHA-256 rollback.
3. MCP `READ_ONLY` policy, `allowed_tools` allowlist, and `--compact-tools` progressive
   tool discovery (`cad://tools/search?q=...`) while keeping the default full tool list intact.
4. Live CAD session bridge (`probe_live_cad_session`, `capture_live_session_snapshot`,
   `cad_list_drivers(include_live_session=True)`, `/api/v1/live-session`, CLI `live-session`).
5. Parametric WWTP hydraulic & sludge elevation generator (`wwtp_drawings.py`,
   `scripts/generate_wwtp_elevation.py`, `/api/v1/env/generate`) + backwater guard.
6. Standalone non-Wenchang `3x30m` bridge calculation (`examples/bridge_3x30m_spec.json`)
   and prominent engineering calculation disclaimers across JSON, Markdown book, UI, and docs.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib

import ezdxf
from fastapi.testclient import TestClient

from cad_skill_core.civil.bridge_calc import run_full_bridge_calculation
from cad_skill_core.civil.bridge_calc_book import generate_bridge_calculation_book_markdown
from cad_skill_core.environmental.wwtp_drawings import (
    audit_wwtp_hydraulics,
    generate_wwtp_hydraulic_bundle,
)
from cad_skill_core.mcp import (
    MCPWorkspaceSandbox,
    call_mcp_tool,
    create_mcp_http_app,
    list_mcp_tools,
    read_mcp_resource,
)
from cad_skill_core.revision.checkpoints import read_operation_log
from cad_skill_core.revision.common import sha256_file
from cad_skill_core.mcp.registry import TOOLS

REPO_ROOT = Path(__file__).resolve().parents[4]


def _parse_frontmatter(md_path: Path) -> dict[str, str]:
    text = md_path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"missing YAML frontmatter in {md_path}"
    end_idx = text.find("\n---\n", 4)
    assert end_idx > 0, f"unclosed YAML frontmatter in {md_path}"
    header = text[4:end_idx]
    out: dict[str, str] = {}
    for line in header.splitlines():
        if ":" in line and not line.startswith(" "):
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def test_root_packaging_repo_metadata_and_five_companion_skills(tmp_path):
    # 1. Root pyproject.toml enables zero-PYTHONPATH `pip install -e .` and `uvx`
    root_toml = REPO_ROOT / "pyproject.toml"
    assert root_toml.is_file()
    parsed = tomllib.loads(root_toml.read_text(encoding="utf-8"))
    assert parsed["project"]["requires-python"] == ">=3.11"
    assert parsed["project"]["scripts"]["cad-skill"] == "cad_skill_core.cli:main"

    # 2. GitHub repo metadata & awesome-cad-agent submission bundle
    meta_json = REPO_ROOT / ".github" / "repo-metadata.json"
    assert meta_json.is_file()
    meta = json.loads(meta_json.read_text(encoding="utf-8"))
    assert "Mechanical" in meta["description"] and "Environmental" in meta["description"]
    assert len(meta["topics"]) >= 10
    assert "mcp-server" in meta["topics"]
    assert "awesome_cad_agent_submission_markdown" in meta

    # 3. Root router SKILL.md + 5 modular companion skills
    root_fm = _parse_frontmatter(REPO_ROOT / "SKILL.md")
    assert root_fm["name"] == "cad-operations"
    assert root_fm.get("description")

    expected_companions = (
        "cad-2d-planner",
        "cad-2d-geometry",
        "cad-font-annotation",
        "cad-gb-standard",
        "cad-revision-and-acceptance",
        "cad-civil-bridge-road",
        "cad-electrical-sld",
        "cad-environmental-water",
    )
    app = create_mcp_http_app(tmp_path / "skills_ws")
    client = TestClient(app)
    try:
        for slug in expected_companions:
            skill_md = REPO_ROOT / "companion-skills" / slug / "SKILL.md"
            assert skill_md.is_file(), f"missing companion skill {skill_md}"
            fm = _parse_frontmatter(skill_md)
            assert fm["name"] == slug
            assert len(fm.get("description", "")) >= 20
            resp = client.get(f"/companion-skills/{slug}/SKILL.md")
            assert resp.status_code == 200
            assert slug in resp.text
    finally:
        app.state.job_manager.shutdown()


def test_modify_where_batch_revision_auto_checkpoints_oplog_and_rollback(tmp_path):
    ws = tmp_path / "rev_ws"
    uploads = ws / "uploads"
    uploads.mkdir(parents=True)
    flange_dxf = uploads / "batch_flange.dxf"

    doc = ezdxf.new("R2018", setup=True)
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    doc.layers.add("OUTLINE", color=7)
    msp = doc.modelspace()
    msp.add_circle((0.0, 0.0), 70.0, dxfattribs={"layer": "OUTLINE"})  # OD 140
    msp.add_circle((0.0, 0.0), 24.0, dxfattribs={"layer": "OUTLINE"})  # Bore 48
    for i in range(6):
        ang = math.radians(i * 60.0)
        msp.add_circle(
            (51.0 * math.cos(ang), 51.0 * math.sin(ang)),
            6.0,
            dxfattribs={"layer": "OUTLINE"},
        )  # 6x Phi12
    doc.saveas(flange_dxf)
    orig_sha = sha256_file(flange_dxf)

    app = create_mcp_http_app(ws)
    client = TestClient(app)
    try:
        # Batch resize all Phi12 circles on OUTLINE -> Phi15 and recolor to green (ACI 3)
        ir_resp = client.post(
            "/api/v1/tasks/revise-ir",
            json={
                "dxf_path": str(flange_dxf),
                "ir": {
                    "schema_version": "cad-revision-ir/v2",
                    "baseline_sha256": orig_sha,
                    "rationale_zh": "批量将节圆上全部 6 个 Φ12 安装孔扩孔为 Φ15，保持内孔 Φ48 与外圆 Φ140 不变",
                    "operations": [
                        {
                            "op": "modify_where",
                            "where": {
                                "dxftype": "CIRCLE",
                                "layer": "OUTLINE",
                                "diameter_eq": 12.0,
                            },
                            "set_diameter": 15.0,
                            "set_color": 3,
                        }
                    ],
                },
                "auto_checkpoint": True,
                "checkpoint_label": "before-batch-phi15",
            },
        )
        assert ir_resp.status_code == 200, ir_resp.text
        ir_data = ir_resp.json()
        assert ir_data["status"] == "applied"
        cp_info = ir_data.get("checkpoint") or {}
        cp_id = cp_info.get("checkpoint_id")
        assert cp_id and cp_id.startswith("cp-")
        assert cp_info["sha256"] == orig_sha

        rev_dxf_art = next(a for a in ir_data["artifacts"] if a["name"].endswith(".dxf"))
        rev_doc = ezdxf.readfile(rev_dxf_art["path"])
        radii = sorted(round(float(e.dxf.radius), 3) for e in rev_doc.modelspace().query("CIRCLE"))
        assert radii == [7.5, 7.5, 7.5, 7.5, 7.5, 7.5, 24.0, 70.0]

        # Verify oplog recorded both checkpoint and revision_ir events
        oplog = read_operation_log(ws / ".cad-checkpoints")
        assert len(oplog) >= 2
        assert any(
            entry.get("operation") == "cad_apply_revision_ir" or entry.get("event") == "ir_revision_applied"
            for entry in oplog
        )

        # Simulate overwriting the working file, then rollback via /api/v1/checkpoints
        shutil.copy2(rev_dxf_art["path"], flange_dxf)
        assert sha256_file(flange_dxf) != orig_sha

        rb_resp = client.post(
            "/api/v1/checkpoints",
            json={
                "action": "rollback",
                "checkpoint_id": cp_id,
                "dxf_path": str(flange_dxf),
            },
        )
        assert rb_resp.status_code == 200, rb_resp.text
        rb_data = rb_resp.json()
        assert rb_data["scene"]["sha256"] == rb_data["inventory"]["sha256"] == orig_sha
        assert rb_data["restored_sha256"] == orig_sha
        assert sha256_file(flange_dxf) == orig_sha
    finally:
        app.state.job_manager.shutdown()


def test_ir_unit_scaling_dimlfac_inheritance_and_cad_float_tolerance(tmp_path):
    from cad_skill_core.revision.ir_engine import execute_revision_ir

    cm_dxf = tmp_path / "cm_plate.dxf"
    doc = ezdxf.new("R2018", setup=True)
    doc.units = 5  # centimeters
    doc.header["$INSUNITS"] = 5
    ds = doc.dimstyles.add("CM_AS_MM")
    ds.dxf.dimlfac = 10.0  # 1 cm doc unit displays as 10 mm
    msp = doc.modelspace()

    # Inside [0..100mm, 0..100mm] = [0..10cm, 0..10cm], with slight CAD round-trip float jitter
    c_in = msp.add_circle((5.0, 5.0), 0.60002)
    # Outside [0..10cm, 0..10cm] — would be wrongly matched if within_box (mm) were not scaled to cm
    c_out = msp.add_circle((20.0, 5.0), 0.60000)
    dim = msp.add_linear_dim(
        base=(5.0, 7.0),
        p1=(4.39998, 5.0),
        p2=(5.60002, 5.0),
        dimstyle="CM_AS_MM",
        text="Φ12",
    )
    dim.render()
    dim_ent = dim.dimension
    doc.saveas(cm_dxf)

    res = execute_revision_ir(
        cm_dxf,
        tmp_path / "ir_out",
        {
            "schema_version": "cad-revision-ir/v2",
            "rationale_zh": "在厘米制图纸中按毫米条件框选将左侧 Φ12 孔改为 Φ16 并同步自定义文字标注",
            "operations": [
                {
                    "op": "modify_where",
                    "unit": "mm",
                    "where": {
                        "dxftype": "CIRCLE",
                        "diameter_eq": 12.0,
                        "within_box": [0.0, 0.0, 100.0, 100.0],
                    },
                    "set_diameter": 16.0,
                    "sync_dimensions": True,
                }
            ],
            "post_conditions": [
                {
                    "check": "untouched_entities",
                    "allowed_handles": [c_in.dxf.handle.lower(), dim_ent.dxf.handle.lower()],
                }
            ],
        },
    )
    assert res["status"] == "applied"
    assert res["verification"]["passed"] is True
    out_doc = ezdxf.readfile(res["output_path"])
    out_msp = out_doc.modelspace()
    c_in_after = out_doc.entitydb[c_in.dxf.handle]
    c_out_after = out_doc.entitydb[c_out.dxf.handle]
    dim_after = next(iter(out_msp.query("DIMENSION")))
    assert math.isclose(float(c_in_after.dxf.radius), 0.8, abs_tol=1e-4)
    assert math.isclose(float(c_out_after.dxf.radius), 0.6, abs_tol=1e-6)
    assert dim_after.dxf.text == "Φ16"


def test_mcp_read_only_policy_allowlist_and_compact_tool_search(tmp_path):
    # 1. Default contract preserves the full tool catalog
    assert len(list_mcp_tools()) == len(TOOLS)

    sample_dir = tmp_path / "ro_ws" / "uploads"
    sample_dir.mkdir(parents=True)
    sample_dxf = sample_dir / "sample.dxf"
    doc = ezdxf.new("R2018", setup=True)
    doc.modelspace().add_circle((0, 0), 20.0)
    doc.saveas(sample_dxf)

    # 2. READ_ONLY policy allows inspection/calculation while blocking all mutations
    ro_sandbox = MCPWorkspaceSandbox(tmp_path / "ro_ws", read_only=True)
    ro_tools = {t["name"] for t in list_mcp_tools(sandbox=ro_sandbox)}
    assert "cad_inventory_dxf" in ro_tools
    assert "cad_score_drawing" in ro_tools
    assert "cad_get_drawing_process" in ro_tools
    assert "cad_civil_bridge_calc" not in ro_tools
    assert "cad_tolerance_and_dfm" not in ro_tools
    assert "cad_generate_mechanical_2d" not in ro_tools
    assert "cad_apply_revision_ir" not in ro_tools

    inv_ok = call_mcp_tool(ro_sandbox, "cad_inventory_dxf", {"dxf_path": str(sample_dxf)})
    assert inv_ok["isError"] is False

    gen_blocked = call_mcp_tool(
        ro_sandbox,
        "cad_generate_mechanical_2d",
        {"markdown_brief": "画一个45钢连接法兰，外径120内孔40厚16"},
    )
    assert gen_blocked["isError"] is True
    assert "READ_ONLY" in gen_blocked["structuredContent"]["error"]

    ro_app = create_mcp_http_app(tmp_path / "ro_http_ws", read_only=True)
    ro_client = TestClient(ro_app)
    try:
        h = ro_client.get("/api/v1/health").json()
        assert h["tool_count"] == len(TOOLS)
        assert h["read_only"] is True
        assert h["exposed_tool_count"] < len(TOOLS)
        env_blocked = ro_client.post("/api/v1/env/generate", json={"spec": {}})
        assert env_blocked.status_code == 403
    finally:
        ro_app.state.job_manager.shutdown()

    # 3. Explicit tool allowlist restricts exposure and execution
    allow_sb = MCPWorkspaceSandbox(
        tmp_path / "allow_ws",
        allowed_tools=["cad_doctor", "cad_inventory_dxf"],
    )
    assert [t["name"] for t in list_mcp_tools(sandbox=allow_sb)] == ["cad_doctor", "cad_inventory_dxf"]
    denied = call_mcp_tool(allow_sb, "cad_civil_bridge_calc", {"mode": "wenchang"})
    assert denied["isError"] is True

    # 4. Compact progressive tool discovery shrinks initial tools/list while cad://tools/search finds specialists
    compact_sb = MCPWorkspaceSandbox(tmp_path / "compact_ws", tool_discovery_mode="compact")
    compact_tools = list_mcp_tools(sandbox=compact_sb)
    assert len(compact_tools) == 6
    search_res = read_mcp_resource(compact_sb, "cad://tools/search?q=bridge")
    search_payload = json.loads(search_res["contents"][0]["text"])
    found_names = {t["name"] for t in search_payload["tools"]}
    assert {"cad_civil_bridge_calc", "cad_generate_civil_bridge"} <= found_names


def test_live_cad_session_probe_and_screenshot_capture(tmp_path):
    ws = tmp_path / "live_ws"
    uploads = ws / "uploads"
    uploads.mkdir(parents=True)
    live_dxf = uploads / "active_drawing.dxf"
    doc = ezdxf.new("R2018", setup=True)
    doc.layers.add("OUTLINE", color=7)
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (120, 0), (120, 80), (0, 80)], close=True, dxfattribs={"layer": "OUTLINE"})
    msp.add_circle((60, 40), 18.0, dxfattribs={"layer": "OUTLINE"})
    doc.saveas(live_dxf)

    sb = MCPWorkspaceSandbox(ws)
    drv_res = call_mcp_tool(
        sb,
        "cad_list_drivers",
        {
            "include_live_session": True,
            "live_dxf_path": str(live_dxf),
            "capture_live_screenshot": True,
        },
    )
    assert drv_res["isError"] is False
    live_info = drv_res["structuredContent"]["live_session"]
    assert live_info["connected"] is True
    assert live_info["mode"] == "watched_dxf_session"
    assert live_info["modelspace_count"] == 2
    assert any(c.get("type") == "image" and c.get("mimeType") == "image/png" for c in drv_res["content"])

    # CLI `live-session --snapshot --out` check
    snap_dir = tmp_path / "cli_live_snap_dir"
    cli_proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "cad_skill_core.cli",
            "live-session",
            "--live-dxf",
            str(live_dxf),
            "--snapshot",
            "--out",
            str(snap_dir),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli_proc.returncode == 0, cli_proc.stderr
    cli_payload = json.loads(cli_proc.stdout)
    snap_png = Path(cli_payload["preview_png_path"])
    assert snap_png.is_file() and snap_png.stat().st_size > 1024


def test_parametric_wwtp_generator_and_hydraulic_backwater_guard(tmp_path):
    spec_path = REPO_ROOT / "examples" / "wwtp_hydraulic_spec.json"
    assert spec_path.is_file()
    spec = json.loads(spec_path.read_text(encoding="utf-8"))

    # 1. Direct Python bundle & CLI script
    out_dir = tmp_path / "wwtp_out"
    bundle = generate_wwtp_hydraulic_bundle(spec, out_dir)
    assert bundle["status"] == "passed"
    assert bundle["hydraulic_audit"]["status"] == "passed"
    assert bundle["hydraulic_audit"]["total_gravity_head_loss_m"] > 0

    dxf_file = out_dir / "wwtp_hydraulic_elevation.dxf"
    png_file = out_dir / "wwtp_hydraulic_elevation.png"
    assert dxf_file.is_file() and png_file.is_file()
    dxf_doc = ezdxf.readfile(dxf_file)
    for req_layer in ("BORDER", "TANK_OUTLINE", "WATER_LINE", "SLUDGE_LINE", "ELEV_MARK"):
        assert req_layer in dxf_doc.layers

    # 2. HTTP `/api/v1/tasks/generate` (Studio `environmental_wwtp`) & `/api/v1/env/generate`
    app = create_mcp_http_app(tmp_path / "env_http_ws")
    client = TestClient(app)
    try:
        resp = client.post("/api/v1/tasks/generate", json={"domain": "environmental_wwtp", "spec": spec})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["domain"] == "environmental_wwtp"
        assert data["hydraulic_audit"]["status"] == "passed"
        assert data["unified_acceptance"]["status"] in {"passed", "pending_confirmation"}
    finally:
        app.state.job_manager.shutdown()

    # 3. Hydraulic backflow guard catches rising water level in gravity flow
    bad_units = [
        {"id": "U1", "name": "沉砂池", "water_level_m": 3.00, "bottom_level_m": 0.50, "lift_pump": False},
        {"id": "U2", "name": "反应池", "water_level_m": 3.45, "bottom_level_m": -1.50, "lift_pump": False},
    ]
    bad_audit = audit_wwtp_hydraulics({"units": bad_units, "receiving_flood_level_m": 1.0})
    assert bad_audit["status"] == "failed"
    assert any(i["code"] == "HYDRAULIC_BACKFLOW_ERROR" for i in bad_audit["issues"])


def test_standalone_3x30m_bridge_spec_and_engineering_disclaimers(tmp_path):
    spec_3x30 = json.loads((REPO_ROOT / "examples" / "bridge_3x30m_spec.json").read_text(encoding="utf-8"))
    assert spec_3x30.get("preset", "") == ""
    assert spec_3x30["n_spans"] == 3
    assert spec_3x30["standard_span_m"] == 30.0
    assert spec_3x30["superstructure"]["n_girders"] == 6

    report = run_full_bridge_calculation(spec_3x30)
    assert report["calculation_status"] == "passed", report.get("failed_checks")
    assert report["independent_cross_check"]["status"] == "passed", report["independent_cross_check"]
    assert report["project_summary"]["n_spans"] == 3
    assert report["project_summary"]["standard_span_m"] == 30.0
    assert report["project_summary"]["n_girders"] == 6
    assert "30m预制T梁" in report["sheet_manifest"]["by_role"]["girder_longitudinal"]["title"]
    assert "三柱式桥墩" in report["sheet_manifest"]["by_role"]["pier_general"]["title"]
    assert "正式施工图设计依据" in report["engineering_disclaimer_zh"]
    assert "licensed structural engineer before construction use" in report["engineering_disclaimer_en"].lower()

    # Verify full 18-sheet DXF generation + reopen-DXF verifier passes on non-Wenchang 3x30m 3-column bridge
    suite_out = tmp_path / "suite_3x30m"
    suite_proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "run_bridge_suite.py"),
            "--preset",
            "custom",
            "--params",
            str(REPO_ROOT / "examples" / "bridge_3x30m_spec.json"),
            "--no-previews",
            "--out",
            str(suite_out),
            "--json",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert suite_proc.returncode == 0, suite_proc.stderr or suite_proc.stdout
    suite_json = json.loads(suite_proc.stdout)
    assert suite_json["status"] == "passed"
    assert suite_json["failed_drawings"] == []

    book_md = tmp_path / "calc_3x30m.md"
    generate_bridge_calculation_book_markdown(report, output_path=book_md)
    book_txt = book_md.read_text(encoding="utf-8")
    assert "[!WARNING]" in book_txt
    assert "非正式设计依据免责声明" in book_txt

    # Verify disclaimers also surface in README_ZH.md, README.md, Showcase, and Studio
    assert "工程计算免责声明" in (REPO_ROOT / "README_ZH.md").read_text(encoding="utf-8")
    assert "Engineering Calculation Disclaimer" in (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "工程计算免责声明" in (REPO_ROOT / "docs" / "index.html").read_text(encoding="utf-8")
