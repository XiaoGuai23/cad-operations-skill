"""Isolated process simulations only. No call here starts AutoCAD."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import ezdxf
import pytest
from reportlab.pdfgen.canvas import Canvas

from cad_skill_core import native_regression as regression
from cad_skill_core.autocad.models import AutoCADErrorDetail, AutoCADNotInstalledError


@pytest.mark.parametrize("value", ["0", "nan", "-inf", "-3"])
def test_invalid_timeout_is_a_usage_error(tmp_path, value):
    with pytest.raises(SystemExit) as exc:
        regression.main(["--output-dir", str(tmp_path), f"--timeout={value}"])
    assert exc.value.code == 2
    assert not list(tmp_path.iterdir())


def test_missing_and_untrusted_are_distinct(tmp_path, monkeypatch):
    def missing(path):
        raise AutoCADNotInstalledError(AutoCADErrorDetail("not-installed", "no native CAD"))

    monkeypatch.setattr(regression.discovery, "discover_autocad", missing)
    assert regression.main(["--output-dir", str(tmp_path)]) == 2
    result = json.loads(next(tmp_path.glob("*/report.json")).read_text(encoding="utf-8"))
    assert result["status"] == "unavailable"
    assert result["steps"][1]["error_code"] == "not-installed"
    inv = result["steps"][0]["inventory"]
    assert [row["display"] for row in inv["dimensions"]] == [["⌀20"], ["100"]]
    assert inv["layers"]["OUTLINE"]["lineweight"] == 70


@pytest.mark.parametrize("defect", [
    "cached", "placeholder", "units", "layer", "circle", "outline", "bulge", "width", "elevation",
    "normal", "linetype", "shifted_origins", "text_placement", "display_placement", "invisible",
])
def test_invalid_fixture_is_blocked_before_discovery(tmp_path, monkeypatch, defect):
    src = regression.resolve_public_doc_or_example_file("examples", regression.FIXTURE)
    doc = ezdxf.readfile(src)
    model = doc.modelspace()
    dim = next(e for e in model.query("DIMENSION") if e.get_measurement() == 20)
    if defect == "cached":
        doc.blocks.get(dim.dxf.geometry).query("MTEXT").first.text = "⌀2000"
    elif defect == "placeholder":
        dim.dxf.text = "??<>"
    elif defect == "units":
        doc.units = 6
    elif defect == "layer":
        doc.layers.get("DIM").lock()
    elif defect == "circle":
        model.query("CIRCLE").first.dxf.radius = 8
    elif defect == "bulge":
        model.query("LWPOLYLINE").first[0] = (0, 0, 0, 0, 0.5)
    elif defect == "width":
        model.query("LWPOLYLINE").first.dxf.const_width = 8
    elif defect == "elevation":
        model.query("LWPOLYLINE").first.dxf.elevation = 10
    elif defect == "normal":
        model.query("CIRCLE").first.dxf.extrusion = (0, 0, -1)
    elif defect == "linetype":
        doc.layers.get("DIM").dxf.linetype = "DASHED"
    elif defect == "shifted_origins":
        dim.dxf.defpoint2 = (50, 60, 0)
        dim.dxf.defpoint3 = (70, 60, 0)
        assert dim.get_measurement() == 20
    elif defect == "text_placement":
        dim.dxf.text_midpoint = (80, 12, 0)
    elif defect == "display_placement":
        doc.blocks.get(dim.dxf.geometry).query("MTEXT").first.dxf.insert = (80, 12, 0)
    elif defect == "invisible":
        dim.dxf.invisible = 1
    else:
        model.query("LWPOLYLINE").first.closed = False
    bad = tmp_path / "wrong.dxf"
    doc.saveas(bad)
    monkeypatch.setattr(regression, "resolve_public_doc_or_example_file", lambda *args: bad)
    monkeypatch.setattr(regression.discovery, "discover_autocad", lambda *args: pytest.fail("discovery"))
    result = json.loads(regression.run_regression(tmp_path).read_text(encoding="utf-8"))
    assert result["steps"][0]["status"] == result["status"] == "failed"
    assert result["steps"][1]["status"] == "not_run"


@pytest.mark.parametrize("defect,failed_stage", [
    (None, None), ("timeout", "save_dwg"), ("exit", "save_dwg"), ("echo", "save_dwg"),
    ("fatal", "save_dwg"), ("changed_source", "save_dwg"), ("invalid_dwg", "save_dwg"),
    ("layer", "inspect_entities"), ("symbol", "inspect_entities"), ("display", "inspect_entities"),
    ("shifted_origins", "inspect_entities"), ("multisheet", "plot_pdf"), ("blank", "render_png"),
])
def test_simulated_process_evidence(tmp_path, monkeypatch, defect, failed_stage):
    if failed_stage in ("render_png", None):
        pytest.importorskip("pypdfium2")
    ident = SimpleNamespace(sha256="a" * 64)
    install = SimpleNamespace(version="2023", core_console_exe=tmp_path / "fake.exe",
                              core_console_identity=ident, acad_identity=ident)
    monkeypatch.setattr(regression.discovery, "discover_autocad", lambda path: install)
    monkeypatch.setattr(regression.executor, "_minimal_environment", lambda *args: {})
    calls = []

    def simulated(installation, argv, *, protected_inputs, absent_outputs, cwd, env,
                  timeout_seconds, stdout_path, stderr_path):
        source, script = protected_inputs
        name = script.stem
        calls.append(name)
        target = Path(env["CAD_REGRESSION_OUTPUT"])
        assert target.parent == source.parent == cwd
        assert not target.exists() and absent_outputs == (target,)
        assert "/isolate" in argv and str(script) in argv and str(source) in argv
        assert timeout_seconds == 15
        marker = "CAD_REGRESSION_" + name.upper()
        stdout_path.write_text(f"echo {marker}" if defect == "echo" else f"\n{marker}\n", encoding="utf-16")
        stderr_path.write_text("Fatal error: test" if defect == "fatal" else "", encoding="utf-16")
        if name == "save_dwg":
            target.write_bytes((b"FAKE!!" if defect == "invalid_dwg" else b"AC1032") + bytes(128))
            if defect == "changed_source":
                source.write_bytes(b"corrupt")
        elif name == "reopen_dwg":
            doc = ezdxf.readfile(cwd / "fixture.dxf")
            dim = doc.modelspace().query("DIMENSION").first
            if defect == "layer":
                doc.layers.get("DIM").dxf.lineweight = 50
            if defect == "symbol":
                dim.dxf.text = "??<>"
            if defect == "display":
                doc.blocks.get(dim.dxf.geometry).query("MTEXT").first.text = "10000"
            if defect == "shifted_origins":
                dim.dxf.defpoint2 = (0, 25, 0)
                dim.dxf.defpoint3 = (100, 25, 0)
            doc.saveas(target)
        else:
            canvas = Canvas(str(target), pagesize=(200, 100))
            if defect != "blank":
                canvas.rect(10, 10, 80, 30)
            canvas.showPage()
            if defect == "multisheet":
                canvas.showPage()
            canvas.save()
        return SimpleNamespace(return_code=1 if defect == "exit" else 0, timed_out=defect == "timeout")

    monkeypatch.setattr(regression.executor, "_run_trusted_process", simulated)
    result = json.loads(regression.run_regression(tmp_path, timeout=15).read_text(encoding="utf-8"))
    steps = result["steps"]
    if failed_stage:
        i = regression.STEPS.index(failed_stage)
        assert steps[i]["status"] == result["status"] == "failed", result
        assert all(s["status"] == "not_run" for s in steps[i + 1:])
    else:
        assert result["status"] == "passed", result
        assert calls == ["save_dwg", "reopen_dwg", "plot_pdf"]
        assert all(s["status"] == "passed" for s in steps)
        assert steps[-1]["output"]["sha256"]
