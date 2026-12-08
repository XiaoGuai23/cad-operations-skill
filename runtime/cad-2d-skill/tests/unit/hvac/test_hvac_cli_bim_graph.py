"""Exercise the public BIM-to-HVAC command with a synthetic two-room building."""
import json

import ezdxf
import pytest

from cad_skill_core.cli import main


@pytest.mark.parametrize("auto_size", [False, True])
def test_generate_hvac_consumes_the_bim_model(tmp_path, capsys, auto_size):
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
