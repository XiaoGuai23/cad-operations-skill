import json

import pytest

from cad_skill_core import native_regression as regression


def test_failed_discovery_records_fixture_and_skips_native_steps(tmp_path, monkeypatch):
    def unavailable(path):
        raise ValueError("test installation is unusable")

    monkeypatch.setattr(regression.discovery, "discover_autocad", unavailable)
    runs = [regression.run_regression(tmp_path) for _ in range(2)]
    assert runs[0].parent != runs[1].parent
    for path in runs:
        report = json.loads(path.read_text(encoding="utf-8"))
        assert report["status"] == "failed"
        stages = {s["name"]: s for s in report["steps"]}
        assert stages["fixture"]["status"] == "passed"
        assert stages["discover"]["error"] == "test installation is unusable"
        assert all(stages[key]["status"] == "not_run" for key in regression.STEPS[2:])


def test_png_comes_from_visible_pdf_content(tmp_path):
    pytest.importorskip("pypdfium2")
    from reportlab.pdfgen.canvas import Canvas

    pdf, png = tmp_path / "plate.pdf", tmp_path / "plate.png"
    canvas = Canvas(str(pdf), pagesize=(200, 100))
    canvas.rect(10, 10, 80, 30)
    canvas.showPage()
    canvas.save()
    result = regression._rasterize(pdf, png)
    assert png.read_bytes().startswith(b"\x89PNG")
    assert (result["width"], result["height"]) == (400, 200)
