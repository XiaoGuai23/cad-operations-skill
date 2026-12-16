"""Ordinary conversion and open-source delivery never require a desktop CAD installation."""
from __future__ import annotations

import base64
import json
from pathlib import Path

import ezdxf
import pytest
from fastapi.testclient import TestClient

from cad_skill_core import cli
from cad_skill_core.cad_drivers import native_ops, vector_pdf_delivery
from cad_skill_core.mcp.http_app import create_mcp_http_app
from cad_skill_core.revision.dwg_ecosystem import compute_dwg_structure_digest


@pytest.fixture(autouse=True)
def no_desktop(monkeypatch):
    from ezdxf.addons import odafc

    def forbidden(*args, **kwargs):
        pytest.fail("The file workflow must not discover or execute desktop CAD or ODA")

    monkeypatch.setattr(native_ops, "select_preferred_installation", forbidden)
    monkeypatch.setattr(native_ops, "execute_native_cad_job", forbidden)
    monkeypatch.setattr(odafc, "is_installed", forbidden)
    monkeypatch.setattr(native_ops, "_find_libredwg_cli", lambda name: None)


@pytest.fixture
def source(tmp_path):
    doc = ezdxf.new("R2018")
    doc.units = 4
    doc.modelspace().add_circle((10, 10), 5)
    path = tmp_path / "plate.dxf"
    doc.saveas(path)
    return path


def test_no_converter_can_still_check_tools_and_record_missing_dwg(capsys):
    assert cli.main(["setup-dwg", "--check-only", "--json"]) == 1
    status = json.loads(capsys.readouterr().out)
    assert status["ready"] is False and status["active_driver"] is None
    assert compute_dwg_structure_digest(None)["status"] == "converter_unavailable"


def test_missing_dwg_digest_tracks_tool_changes_without_restart(tmp_path, monkeypatch):
    # A running service can gain a converter in the existing tools directory,
    # or lose a reader before the next request. No PATH change is involved.
    tools = {}
    monkeypatch.setattr(native_ops, "_find_libredwg_cli", tools.get)
    assert compute_dwg_structure_digest(None)["status"] == "converter_unavailable"
    tools["dxf2dwg"] = tmp_path / "writer"
    assert compute_dwg_structure_digest(None)["status"] == "converter_unavailable"
    tools["dwg2dxf"] = tmp_path / "reader"
    assert compute_dwg_structure_digest(None)["status"] == "not_provided"
    tools.pop("dwg2dxf")
    assert compute_dwg_structure_digest(None)["status"] == "converter_unavailable"
    assert compute_dwg_structure_digest(None, converter_status={"export_ready": True})["status"] == "not_provided"


def test_no_converter_import_export_and_studio_are_offline(tmp_path, source):
    original = source.read_bytes()
    binary = b"AC1032" + bytes(128)
    dwg = tmp_path / "input.dwg"
    dwg.write_bytes(binary)
    assert native_ops.convert_dwg_to_dxf_verified(dwg, tmp_path / "in")["status"] == "unavailable"
    assert native_ops.convert_dxf_to_dwg_verified(source, tmp_path / "out")["status"] == "unavailable"
    with TestClient(create_mcp_http_app(tmp_path / "web")) as client:
        assert client.get("/api/v1/drivers/dwg-status").json()["ready"] is False

        def upload(name, data):
            return client.post("/api/v1/uploads", json={
                "filename": name, "content_base64": base64.b64encode(data).decode("ascii"),
            })

        failed = upload("plate.dwg", binary)
        assert failed.status_code == 422
        assert failed.json()["status"] == "dwg_converter_unavailable"
        assert "DXF" in failed.json()["detail"]
        # Preserve the importer workaround for text DXF with a wrong extension.
        imported = upload("mislabeled.dwg", original)
        assert imported.status_code == 200, imported.text
        assert imported.json()["conversion_driver"] == "dxf-passthrough"
        exported = client.post("/api/v1/tasks/export-dwg", json={"dxf_path": imported.json()["uploaded_path"]})
        assert exported.status_code == 422
        assert exported.json()["status"] == "dwg_converter_unavailable"
        assert "DXF" in exported.json()["detail"]
    assert dwg.read_bytes() == binary and source.read_bytes() == original
    assert not list((tmp_path / "out").glob("*.dwg"))


def test_readback_cannot_claim_text_dxf_as_dwg(tmp_path, source):
    mislabeled = tmp_path / "pretend.dwg"
    mislabeled.write_bytes(source.read_bytes())
    with pytest.raises(ValueError, match="AC10"):
        native_ops.convert_dwg_to_dxf_verified(mislabeled, tmp_path / "rb", libredwg_only=True)


@pytest.mark.parametrize("available", [None, "dwg2dxf", "dxf2dwg"])
def test_missing_or_partial_pair_keeps_vector_pdf_and_reports_pending(tmp_path, monkeypatch, source, available):
    monkeypatch.setattr(native_ops, "_find_libredwg_cli", lambda name: tmp_path / name if name == available else None)
    report = vector_pdf_delivery.run_opensource_vector_delivery_verification(source, tmp_path / "out")
    assert report["status"] == "pending_confirmation"
    assert report["checks"]["dwg_reopen_audit"]["status"] == "pending_confirmation"
    assert report["checks"]["pdf_independent_replot_compare"]["status"] == "passed"
    assert not report["bound_files"].get("delivered_dwg")
    assert Path(report["bound_files"]["delivered_pdf"]["path"]).is_file()


def test_tools_disappear_after_probe_without_switching_driver(tmp_path, monkeypatch, source):
    monkeypatch.setattr(native_ops, "probe_dwg_converter_status",
                        lambda **kw: {"active_driver": "libredwg", "export_ready": True})
    report = vector_pdf_delivery.run_opensource_vector_delivery_verification(source, tmp_path / "out")
    assert report["checks"]["dwg_reopen_audit"]["status"] == "pending_confirmation"
    assert not report["bound_files"].get("delivered_dwg")
    assert Path(report["bound_files"]["delivered_pdf"]["path"]).is_file()


def test_reader_missing_after_write_never_publishes_a_candidate(tmp_path, monkeypatch, source):
    def staged_writer(src, output, **options):
        assert options["libredwg_only"] is True
        path = output / "temporary.dwg"
        path.write_bytes(b"AC1032" + bytes(128))
        return {"status": "succeeded", "driver_id": "libredwg", "dwg_path": str(path)}

    monkeypatch.setattr(native_ops, "_write_dwg_candidate", staged_writer)
    result = native_ops.convert_dxf_to_dwg_verified(source, tmp_path / "out")
    assert result["status"] == "failed" and result["error_code"] == "verification-failed"
    assert not list((tmp_path / "out").glob("*.dwg"))
