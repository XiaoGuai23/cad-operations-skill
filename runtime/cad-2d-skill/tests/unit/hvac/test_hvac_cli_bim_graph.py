"""Exercise the public BIM-to-HVAC command with a synthetic two-room building."""
import json
from pathlib import Path

import ezdxf
import pytest

from cad_skill_core.cli import main
from cad_skill_core.mcp import MCPWorkspaceSandbox, call_mcp_tool


@pytest.fixture
def bim_base(tmp_path):
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    doc.layers.add("WALL", color=7)
    msp = doc.modelspace()
    for y in (0.0, 240.0, 5760.0, 6000.0):
        msp.add_line((0, y), (12000, y), dxfattribs={"layer": "WALL"})
    for x in (0.0, 240.0, 5880.0, 6120.0, 11760.0, 12000.0):
        msp.add_line((x, 0), (x, 6000), dxfattribs={"layer": "WALL"})
    for x, name in ((2000, "101 办公室"), (8000, "102 会议室")):
        msp.add_text(name, dxfattribs={"height": 250, "insert": (x, 3000)})
    base = tmp_path / "base.dxf"
    doc.saveas(base)
    return base


@pytest.mark.parametrize("auto_size", [False, True])
def test_generate_hvac_consumes_the_bim_model(bim_base, tmp_path, capsys, auto_size):
    base = bim_base
    out = tmp_path / "sheets"
    argv = ["generate-hvac", "--bim-graph", "--base-dxf", str(base), "--out", str(out), "--json"]
    if auto_size:
        argv.append("--auto-size")
    code = main(argv)
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    result = json.loads(captured.out)
    assert result["status"] == "succeeded"
    assert result["topology_validation"]["valid"]
    assert result["audit_summary"]["error_count"] == 0
    assert (out / "暖施-03_三层供暖平面图.dxf").is_file()
    assert len(list(out.glob("*.dxf"))) == 5
    if auto_size:
        for sheet in result["sheets"]:
            sizing = sheet["hydraulic_sizing"]
            assert "riser_balancing_schedule" in sizing
            assert "optimized_model" not in sizing


@pytest.mark.parametrize("auto_size", [False, True])
def test_mcp_hvac_bim_suite_uses_real_floor_titles(bim_base, tmp_path, auto_size):
    sandbox = MCPWorkspaceSandbox(tmp_path / "workspace", allowed_read_roots=[tmp_path])
    result = call_mcp_tool(
        sandbox, "cad_generate_hvac",
        {"mode": "suite", "base_dxf_path": str(bim_base), "tianzheng_bim_graph": True,
         "floors": 3, "auto_size": auto_size, "include_audit": True},
        include_ui_views=False,
    )
    assert result["isError"] is False, result
    payload = result["structuredContent"]
    assert payload["topology_validation"]["valid"]
    assert payload["audit"]["overall_passed"]
    assert len(payload["sheets"]) == 5
    assert len(payload["bim_graph"]["rooms"]) == 2
    plans = {sheet["sheet_key"]: sheet for sheet in payload["sheets"]}
    for key, number, title in (
        ("plan_2_4f", "暖施-02", "二层供暖平面图"),
        ("plan_5f", "暖施-03", "三层供暖平面图"),
    ):
        plan = plans[key]
        path = Path(plan["dxf_path"])
        assert path.name == f"{number}_{title}.dxf"
        assert f"图名：{title}" in [e.dxf.text for e in ezdxf.readfile(path).modelspace().query("TEXT")]
