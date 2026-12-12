"""Check WWTP deliverables, project preferences and failure propagation end to end."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

import ezdxf
from fastapi.testclient import TestClient
import pytest

from cad_skill_core.cli import main
from cad_skill_core.mcp.http_app import WebEnvironmentalGenerateRequest, WebGenerateRequest, create_mcp_http_app
from cad_skill_core.mcp.registry import GenerateWWTPArgs, MCPWorkspaceSandbox, call_mcp_tool
from cad_skill_core.mcp.schema_parity import extract_cli_subparser_choices, extract_model_enum_values
from cad_skill_core.standards.preference_memory import default_preference_memory_path, teach_preferences_from_text


def test_all_wwtp_modes_reachable() -> None:
    cli = extract_cli_subparser_choices()["generate-wwtp"]["mode"]
    modes = {m.replace("-", "_") for m in cli}
    assert modes == set(extract_model_enum_values(GenerateWWTPArgs, "mode"))
    assert modes == set(extract_model_enum_values(WebEnvironmentalGenerateRequest, "mode"))
    assert modes == set(extract_model_enum_values(WebGenerateRequest, "wwtp_mode"))


@pytest.mark.parametrize("mode", ["yard-piping", "auto-route-yard", "valve-vault", "storm-routing"])
def test_new_wwtp_commands_work_from_project_directory(tmp_path, monkeypatch, capsys, mode):
    monkeypatch.chdir(tmp_path)
    args = ["generate-wwtp", "--mode", mode, "--json"]
    if mode == "valve-vault":
        args += ["--dn-mm", "800"]
    if mode != "storm-routing":
        args += ["--out", "output"]
    assert main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["mode"] == mode
    if mode == "storm-routing":
        assert result["basins"] and "overall_passed" in result
        assert not list(tmp_path.iterdir())
        return
    doc = ezdxf.readfile(result["dxf_path"])
    assert not doc.audit().has_errors
    texts = [t.dxf.text for t in doc.modelspace().query("TEXT")]
    if mode == "valve-vault":
        assert result["dn_mm"] == 800 and any("DN800" in text for text in texts)
    else:
        assert result["schedule_manhole_count"] > 0
        assert result["clash_audit"]["passed"]
        if mode == "auto-route-yard":
            assert result["after_clash_count"] == 0 and result["resolved_pipes"]


@pytest.mark.parametrize("args", [
    ["--mode", "valve-vault", "--dn-mm", "0", "--out", "out"],
    ["--mode", "valve-vault", "--stem", "../other", "--out", "out"],
    ["--mode", "auto-route-yard"],
    ["--mode", "yard-piping", "--dn-mm", "900", "--out", "out"],
])
def test_invalid_wwtp_drawing_request_writes_nothing(tmp_path, monkeypatch, args):
    monkeypatch.chdir(tmp_path)
    assert main(["generate-wwtp", *args, "--json"]) == 2
    assert not list(tmp_path.iterdir())


def test_infeasible_lp_keeps_diagnostics_across_cli_mcp_http_and_stream(tmp_path, capsys):
    spec = {"max_cover_depth_m": 0.95}
    spec_path = tmp_path / "infeasible.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    assert main(["generate-wwtp", "--mode", "lp-inverts", "--spec", str(spec_path), "--json"]) == 1
    cli = json.loads(capsys.readouterr().out)
    assert cli["status"] == "infeasible" and not cli["passed"]
    mcp = call_mcp_tool(MCPWorkspaceSandbox(tmp_path), "cad_generate_wwtp", {"mode": "lp_inverts", "spec": spec})
    assert mcp["isError"] and mcp["structuredContent"]["message_zh"] == cli["message_zh"]
    app = create_mcp_http_app(tmp_path)
    args = {"domain": "environmental_wwtp", "wwtp_mode": "lp_inverts", "spec": spec}
    with TestClient(app) as client:
        for url, body in [
            ("/api/v1/tasks/generate", args),
            ("/api/v1/env/generate", {"mode": "lp_inverts", "spec": spec}),
        ]:
            resp = client.post(url, json=body)
            assert resp.status_code == 422
            assert resp.json()["message_zh"] == cli["message_zh"]
        stream = client.post("/api/v1/tasks/generate-stream", json=args)
        events = [json.loads(s[5:]) for s in stream.text.splitlines() if s.startswith("data:")]
        assert events[-2]["ok"] is False and events[-2]["payload"]["status"] == "infeasible"
        assert events[-1]["ok"] is False


def test_lp_failure_invalidates_bundle_without_changing_steady_state(tmp_path, capsys):
    spec = {"optimize_inverts_lp": True, "max_cover_depth_m": 0.95}
    src = tmp_path / "spec.json"
    src.write_text(json.dumps(spec), encoding="utf-8")
    assert main(["generate-wwtp", "--spec", str(src), "--out", str(tmp_path), "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["steady_state_status"] == "passed" and report["status"] == "failed"
    assert report["lp_invert_solution"]["status"] == "infeasible"
    assert "invert_schedule" not in report
    audit = next(Path(a["path"]) for a in report["artifacts"] if a["name"].endswith(".json"))
    saved = json.loads(audit.read_text(encoding="utf-8"))
    assert saved["bundle_status"] == "failed" and saved["invert_optimization_status"] == "infeasible"
    texts = ezdxf.readfile(report["dxf_path"]).modelspace().query("TEXT")
    assert any("管底优化未通过" in t.dxf.text for t in texts)


def test_project_precision_is_shared_without_learning_a_single_drawing_override(tmp_path, capsys):
    memory = default_preference_memory_path(tmp_path)
    teach_preferences_from_text(memory, "以后本项目污水厂高程图水位标注统一保留两位小数。")
    original = memory.read_bytes()
    assert main(["generate-wwtp", "--out", str(tmp_path), "--memory", str(memory),
                 "--notes", "这次水位保留三位小数。", "--json"]) == 0
    one = json.loads(capsys.readouterr().out)
    assert one["preference_resolution"]["water_level_decimals"] == 3
    result = call_mcp_tool(MCPWorkspaceSandbox(tmp_path), "cad_generate_wwtp", {})
    assert not result["isError"]
    other = result["structuredContent"]
    assert other["preference_resolution"]["water_level_decimals"] == 2
    assert other["hydraulic_audit"]["head_drops"] == one["hydraulic_audit"]["head_drops"]
    assert memory.read_bytes() == original


def test_studio_distinguishes_freeboard_from_overflow_and_negative_elevations():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js unavailable")
    utils = Path(__file__).resolve().parents[2] / "src/cad_skill_core/web_assets/assets/studio/core-utils.js"
    script = utils.read_text(encoding="utf-8") + """
const assert = require("node:assert/strict");
const box = {style:{}}, document = {getElementById: () => box};
let kind;
function setAlert(text, status) { kind = status; }
const base = {status:"passed", basins:[{peak_water_level_m:-1.13}], overall_passed:true};
showStormResult2D(base);
assert.equal(kind, "ok");
assert.match(box.innerHTML, /-1.13/);
showStormResult2D({...base, overall_passed:false, compliance_status:"freeboard_insufficient",
    freeboard_warnings:[{basin_name:"<A>", min_freeboard_m:0.1, min_required_freeboard_m:0.3}]});
assert.equal(kind, "warn");
assert.match(box.innerHTML, /&lt;A&gt;.*0.1.*0.3/);
showStormResult2D({...base, status:"overflow_detected", first_overflow:{basin_name:"B",time_min:12}});
assert.equal(kind, "warn");
assert.match(box.innerHTML, /B.*12 min/);
"""
    subprocess.run([node, "-"], input=script, text=True, encoding="utf-8", check=True)


def test_tank_detour_example_marks_original_and_keeps_both_manhole_positions(tmp_path, capsys):
    spec = Path(__file__).resolve().parents[4] / "examples/wwtp_yard_spec.json"
    args = ["generate-wwtp", "--spec", str(spec), "--out", str(tmp_path), "--json"]
    assert main([*args, "--mode", "yard-piping"]) == 1
    original = json.loads(capsys.readouterr().out)
    finding = original["clash_audit"]["issues"][0]
    assert (finding["marker"], finding["x_m"], finding["y_m"]) == ("C01", 20, 10)
    before = ezdxf.readfile(original["dxf_path"]).modelspace()
    assert before.query('TEXT[layer=="CLASH"]').first.dxf.text == "C01"
    assert len(before.query('CIRCLE[layer=="CLASH"]')) == 1

    assert main([*args, "--mode", "auto-route-yard"]) == 0
    proposal = json.loads(capsys.readouterr().out)
    assert proposal["after_clash_count"] == 0 and proposal["before_clash_count"] == 1
    pipes = proposal["resolved_pipes"]
    assert (pipes[0]["x1_m"], pipes[0]["y1_m"]) == (0, 10)
    assert (pipes[-1]["x2_m"], pipes[-1]["y2_m"]) == (40, 10)
    assert len(pipes) >= 3 and proposal["added_bend_manhole_count"] == len(pipes) - 1
    after = ezdxf.readfile(proposal["dxf_path"]).modelspace()
    assert not after.query('*[layer=="CLASH"]')
    assert len(after.query('CIRCLE[layer=="MANHOLE"]')) == len(pipes) + 1
    assert any("X=40.00   Y=10.00   Z底=-2.100" in e.dxf.text for e in after.query("TEXT"))
