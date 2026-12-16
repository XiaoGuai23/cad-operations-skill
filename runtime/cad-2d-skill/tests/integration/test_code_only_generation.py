"""Regression tests for offline drawing generation and optional desktop probes."""

import pytest

from cad_skill_core import pipeline
from cad_skill_core import cad_drivers
from cad_skill_core.cad_drivers import registry
from cad_skill_core.modeling3d import Model3DSpec, adapters, project_model3d_to_drawing_spec, run_3d_task


@pytest.fixture
def box():
    return Model3DSpec.model_validate(
        {
            "schema_version": "1.0",
            "project": {"name": "Test box", "drawing_number": "BOX-01"},
            "body": {"kind": "box", "width": 100, "depth": 60, "height": 30, "source_id": "src"},
            "provenance": [{"id": "src", "file": "brief.md", "locator": "line 1", "confidence": 1.0}],
        }
    )


def test_code_only_fonts_keep_explicit_and_system_roots(box, tmp_path, monkeypatch):
    def unexpected_scan():
        pytest.fail("Code-only font lookup must not scan installed CAD products")

    monkeypatch.setattr(registry, "discover_installed_cad_font_roots", unexpected_scan)
    monkeypatch.setenv("WINDIR", str(tmp_path / "Windows"))
    seen = []
    monkeypatch.setattr(pipeline, "discover_fonts", seen.extend)
    monkeypatch.setattr(pipeline, "resolve_font", lambda *args: None)
    options = pipeline.PipelineOptions(autocad_path=tmp_path / "configured")
    pipeline._resolve_fonts(project_model3d_to_drawing_spec(box), options)
    assert seen == [tmp_path / "configured" / "Fonts", tmp_path / "Windows" / "Fonts"]


@pytest.mark.parametrize("with_sheet", [False, True])
def test_code_only_3d_skips_desktop_discovery(box, tmp_path, monkeypatch, with_sheet):
    def unexpected(*args, **kwargs):
        pytest.fail("Default generation must not discover or run desktop CAD")

    monkeypatch.setattr(registry, "discover_installed_cad_font_roots", unexpected)
    monkeypatch.setattr(pipeline, "execute_autocad", unexpected)
    monkeypatch.setattr(cad_drivers, "execute_native_cad_job", unexpected)
    monkeypatch.setattr(adapters, "_probe_desktop_capabilities", unexpected)
    result = run_3d_task(box, tmp_path, with_2d_sheet=with_sheet)
    assert result["status"] == "passed"
    assert result["native_cad"]["status"] == "disabled"
    assert (tmp_path / "sheet2d.dxf").is_file() == with_sheet
    assert (tmp_path / "autocad-3d.scr").is_file()
    caps = result["capabilities"]
    for backend in ("builtin_manifold_mesh", "build123d_brep", "cadquery_brep", "autocad_3dsolid_script"):
        assert isinstance(caps[backend]["available"], bool)
    for backend in ("freecad_headless", "solidworks_com"):
        assert caps[backend]["status"] == "not_probed"
        assert caps[backend]["available"] is None
    assert caps["solidworks_com"]["pywin32_installed"] is None
    assert caps["solidworks_com"]["solidworks_detected"] is None
    assert caps["freecad_headless"]["executable"] is None


def test_explicit_diagnostics_distinguish_missing_from_unprobed(monkeypatch):
    missing = {"freecad_headless": {"available": False, "executable": None}}
    monkeypatch.setattr(adapters, "_probe_desktop_capabilities", lambda: missing)
    assert adapters.probe_3d_capabilities()["freecad_headless"] == missing["freecad_headless"]
    assert adapters.probe_3d_capabilities(skip_native=True)["freecad_headless"]["available"] is None


def test_doctor_defaults_skip_desktop_discovery_for_2d_and_3d(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from cad_skill_core import environment
    from cad_skill_core.mcp import create_mcp_http_app

    def unexpected(*args, **kwargs):
        pytest.fail("The offline doctor requested desktop discovery")

    monkeypatch.setattr(environment, "_probe_native", unexpected)
    monkeypatch.setattr(environment, "_candidate_files", unexpected)
    monkeypatch.setattr(adapters, "_probe_desktop_capabilities", unexpected)
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        for options in ({}, {"skip_native": True, "refresh": True}):
            response = client.post("/api/v1/doctor", json=options)
            assert response.status_code == 200, response.text
            report = response.json()
            assert report["native_discovery"]["status"] == "not_requested"
            assert report["capabilities_3d"]["solidworks_com"]["status"] == "not_probed"
