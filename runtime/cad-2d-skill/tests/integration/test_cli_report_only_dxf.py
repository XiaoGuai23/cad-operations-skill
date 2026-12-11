"""Regression coverage for the report-only existing-DXF entry point."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import ezdxf

from cad_skill_core.cli import main


def _sample(path: Path, *, tampered: bool = False, paper_only: bool = False) -> str | None:
    doc = ezdxf.new("R2010")
    doc.units = 4
    doc.layers.new("OUTLINE")
    doc.layers.new("DIM")
    if paper_only:
        doc.layout().add_line((0, 0), (10, 0), dxfattribs={"layer": "OUTLINE"})
        doc.saveas(path)
        return None
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (100, 0), (100, 50), (0, 50)], close=True, dxfattribs={"layer": "OUTLINE"})
    handle = None
    if tampered:
        dim = msp.add_linear_dim(
            base=(0, -15), p1=(0, 0), p2=(100, 0), angle=0, text="80",
            dxfattribs={"layer": "DIM"},
        )
        dim.render()
        handle = dim.dimension.dxf.handle
    doc.saveas(path)
    return handle


def test_report_only_cli_preserves_source_and_identifies_overridden_dimension(tmp_path, capsys):
    dxf = tmp_path / "incoming drawing.dxf"
    handle = _sample(dxf, tampered=True)
    original = dxf.read_bytes()

    assert main(["audit-dxf", str(dxf), "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["geometry_scope"] == "modelspace"
    assert result["review_status"] == "findings"
    assert result["sha256"] == hashlib.sha256(original).hexdigest()
    finding = next(issue for issue in result["issues"] if issue["code"] == "TAMPERED_DIMENSION_TEXT")
    assert finding["handles"] == [handle]
    assert finding["measured_value"] == 100
    assert finding["displayed_value"] == 80
    assert set(tmp_path.iterdir()) == {dxf}
    assert dxf.read_bytes() == original


def test_report_only_cli_does_not_treat_empty_modelspace_as_clean(tmp_path, capsys):
    empty = tmp_path / "paper-only.dxf"
    _sample(empty, paper_only=True)
    assert main(["audit-dxf", str(empty), "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["entity_count"] == 0
    assert report["review_status"] == "unverified"

    clean = tmp_path / "clean.DXF"
    _sample(clean)
    assert main(["audit-dxf", str(clean), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["review_status"] == "no_findings"
    assert report["issues"] == []


def test_report_only_cli_rejects_dwg_and_parse_errors(tmp_path, capsys):
    for name in ("input.dwg", "bad.dxf"):
        src = tmp_path / name
        src.write_bytes(b"not a drawing")
        assert main(["audit-dxf", str(src), "--json"]) == 2
        emitted = capsys.readouterr()
        assert emitted.out == ""
        assert json.loads(emitted.err)["status"] == "error"
        assert src.read_bytes() == b"not a drawing"


def test_report_only_cli_rejects_source_hash_drift(tmp_path, capsys, monkeypatch):
    src = tmp_path / "changing.dxf"
    _sample(src)
    original = src.read_bytes()
    # Simulate an independent edit between the auditor's hash and publication.
    import cad_skill_core.inspection.legacy_audit as audit

    real_audit = audit.audit_legacy_dxf

    def changed(path):
        report = real_audit(path)
        path.write_bytes(path.read_bytes() + b"\n")
        return report

    monkeypatch.setattr(audit, "audit_legacy_dxf", changed)
    assert main(["audit-dxf", str(src), "--json"]) == 2
    emitted = capsys.readouterr()
    assert emitted.out == ""
    assert "changed during audit" in json.loads(emitted.err)["error"]
    assert src.read_bytes() == original + b"\n"


def test_review_only_mcp_uses_read_only_separately_from_revision_domain(tmp_path):
    from cad_skill_core.mcp.registry import call_mcp_tool, list_mcp_tools
    from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox

    src = tmp_path / "review.dxf"
    _sample(src, tampered=True)
    original = src.read_bytes()
    domain_only = MCPWorkspaceSandbox(tmp_path / "write-workspace", domains=["revision"])
    assert "cad_apply_revision_ir" in {item["name"] for item in list_mcp_tools(sandbox=domain_only)}

    read_only = MCPWorkspaceSandbox(tmp_path, domains=["revision"], read_only=True)
    names = {item["name"] for item in list_mcp_tools(sandbox=read_only)}
    assert {"cad_inventory_dxf", "cad_audit_legacy_drawing"} <= names
    assert "cad_apply_revision_ir" not in names
    audited = call_mcp_tool(read_only, "cad_audit_legacy_drawing", {"dxf_path": str(src), "auto_clean": False})
    assert not audited["isError"]
    assert audited["structuredContent"]["sha256"] == hashlib.sha256(original).hexdigest()
    assert src.read_bytes() == original
    assert not (tmp_path / "tasks").exists()
