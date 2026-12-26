"""Project-specific editability checks on delivery DWG readback."""
from __future__ import annotations

import json
from pathlib import Path

import ezdxf
from ezdxf.lldxf.const import VSF_VIEWPORT_ZOOM_LOCKING
import pytest

from cad_skill_core.cad_drivers.native_ops import convert_dxf_to_dwg_verified, probe_dwg_converter_status
from cad_skill_core.cli import main
from cad_skill_core.inspection import run_unified_acceptance
from cad_skill_core.inspection.project_editability import (
    EditabilityRules, inspect_editability, load_project_rules, project_editability_check,
)
from cad_skill_core.revision.common import sha256_file


RULES = {
    "schema": "cad-project-editability/v1",
    "layers": [
        {"layer": "DIM", "allowed_types": ["DIMENSION"], "minimum_counts": {"DIMENSION": 1}},
        {"layer": "FILL", "associative_hatches": True},
    ],
    "viewports": [{"layout": "Sheet-A", "layer": "VP", "scale": 0.5, "locked": True}],
}


def _drawing(path, degraded=False):
    doc = ezdxf.new("R2018", setup=True)
    for layer in ("DIM", "FILL", "VP", "ARCH"):
        doc.layers.new(layer)
    model = doc.modelspace()
    dim = model.add_linear_dim(base=(0, 12), p1=(0, 0), p2=(10, 0), dxfattribs={"layer": "DIM"})
    dim.render()
    if degraded:
        parts = dim.dimension.explode()
        for part in parts:
            part.dxf.layer = "DIM"
    outline = [(0, 0), (10, 0), (10, 5), (0, 5)]
    boundary = model.add_lwpolyline(outline, close=True)
    hatch = model.add_hatch(dxfattribs={"layer": "FILL"})
    ring = hatch.paths.add_polyline_path(outline, is_closed=True)
    if not degraded:
        hatch.associate(ring, [boundary])
    layout = doc.layouts.new("Sheet-A")
    layout.add_viewport(center=(30, 20), size=(20, 10), view_center_point=(5, 2.5),
                        view_height=20, dxfattribs={"layer": "VP", "flags": 0 if degraded else VSF_VIEWPORT_ZOOM_LOCKING})
    doc.saveas(path)
    return ezdxf.readfile(path)


def test_equally_drawable_objects_retain_native_semantics(tmp_path):
    rules = EditabilityRules.model_validate(RULES)
    good = _drawing(tmp_path / "good.dxf")
    assert inspect_editability(good, rules) == []
    bad = _drawing(tmp_path / "bad.dxf", degraded=True)
    findings = inspect_editability(bad, rules)
    assert {f["code"] for f in findings} >= {
        "native_count_below_minimum", "unexpected_entity_type", "hatch_not_associative",
        "hatch_boundary_unlinked", "viewport_lock",
    }
    hatch = good.modelspace().query("HATCH").first
    source = good.entitydb[hatch.paths[0].source_boundary_objects[0]]
    source.discard_reactor_handle(hatch.dxf.handle)
    hatch.paths[0].source_boundary_objects.append("FFFF")
    viewport = next(v for v in good.layouts.get("Sheet-A").query("VIEWPORT") if v.dxf.id != 1)
    viewport.dxf.view_height *= 2
    findings = inspect_editability(good, rules)
    assert [(f["reason"], f["boundary_handle"]) for f in findings if f["code"] == "hatch_boundary_invalid"] == [
        ("missing_back_reference", source.dxf.handle), ("missing_entity", "FFFF")]
    scale_issue = next(f for f in findings if f["code"] == "viewport_scale")
    assert (scale_issue["layout"], scale_issue["handle"], scale_issue["actual"]) == ("Sheet-A", viewport.dxf.handle, 0.25)


def test_reference_rules_are_optional_and_walk_nested_insert_layers(tmp_path):
    doc = _drawing(tmp_path / "ref.dxf")
    detail = doc.blocks.new("detail")
    underlay_def = doc.add_underlay_def("survey.pdf")
    underlay = detail.add_underlay(underlay_def)
    img = detail.add_image(doc.add_image_def("survey.png", size_in_pixel=(10, 10)), (0, 0), (10, 10))
    xref = doc.add_xref_def("survey.dwg", "survey-ref")
    ref = detail.add_blockref("survey-ref", (0, 0))
    insert = doc.modelspace().add_blockref("detail", (0, 0), dxfattribs={"layer": "ARCH"})
    assert inspect_editability(doc, EditabilityRules.model_validate(RULES)) == []
    rules = EditabilityRules.model_validate({
        "schema": RULES["schema"], "layers": [{"layer": "ARCH", "forbidden_objects": ["underlay", "image", "xref"]}]
    })
    findings = inspect_editability(doc, rules)
    assert {(f["kind"], f["handle"]) for f in findings} == {
        ("underlay", underlay.dxf.handle), ("image", img.dxf.handle), ("xref", ref.dxf.handle)}
    assert all(f["effective_layer"] == "ARCH" and f["insert_handles"] == [insert.dxf.handle] for f in findings)


def test_pending_delivery_and_unconfigured_cli(tmp_path, capsys):
    source = tmp_path / "drawing.dxf"
    _drawing(source)
    path = tmp_path / "project.json"
    path.write_text(json.dumps(RULES))
    args = ["acceptance", str(source), "--tier", "delivery", "--no-native", "--json"]
    main(args)
    assert "project_editability" not in json.loads(capsys.readouterr().out)["checks_by_id"]
    main([*args, "--editability-rules", str(path)])
    result = json.loads(capsys.readouterr().out)
    check = result["checks_by_id"]["project_editability"]
    assert check["status"] == "pending_confirmation"
    assert check["evidence"]["rules_sha256"] == sha256_file(path)
    assert "verified_dwg_readback" in result["summary"]["missing_evidence"]


def test_real_dwg_conversion_detects_degraded_delivery(tmp_path, monkeypatch):
    if not probe_dwg_converter_status(libredwg_only=True)["ready"]:
        pytest.skip("DWG writer and reader are required")
    from cad_skill_core.inspection import unified_acceptance as ua
    source, bad = tmp_path / "source.dxf", tmp_path / "bad.dxf"
    _drawing(source)
    _drawing(bad, degraded=True)
    path = tmp_path / "project.json"
    path.write_text(json.dumps(RULES))
    delivery = convert_dxf_to_dwg_verified(bad, tmp_path / "saved")
    assert delivery["status"] == "succeeded", delivery
    dwg = Path(delivery["dwg_path"])
    original_sha = sha256_file(dwg)
    entry = {"path": str(dwg), "sha256": original_sha}

    # Replace only unrelated PDF and generation stages. Rules read the real saved DWG.
    def already_created(source_dxf, **kwargs):
        return {"status": "passed", "driver": {"product_name": "test"},
                "bound_files": {"delivered_dwg": entry, "delivered_pdf": {"page_count": 1}}}

    monkeypatch.setattr(ua, "run_formal_delivery_verification", already_created)
    report = run_unified_acceptance(source, tier="delivery", editability_rules=path)
    check = report["checks_by_id"]["project_editability"]
    assert report["status"] == check["status"] == "failed", check
    assert check["evidence"]["delivered_dwg_sha256"] == sha256_file(dwg) == original_sha
    assert any(f["code"] == "native_count_below_minimum" and f["entity_type"] == "DIMENSION"
               for f in check["evidence"]["findings"]), check
    assert check["evidence"]["readback_dxf_sha256"]


def test_dxf_disguised_as_dwg_fails_before_readback(tmp_path):
    path = tmp_path / "rules.json"
    path.write_text(json.dumps(RULES))
    mislabeled = tmp_path / "bad.dwg"
    _drawing(mislabeled)
    rules, binding = load_project_rules(path)
    check = project_editability_check(rules, binding, {"path": str(mislabeled), "sha256": sha256_file(mislabeled)})
    assert check["status"] == "failed"
    assert "DWG magic" in check["evidence"]["error"]


def test_cli_checks_existing_dwg_without_source_dxf(tmp_path, capsys):
    if not probe_dwg_converter_status(libredwg_only=True)["ready"]:
        pytest.skip("DWG writer and reader are required")
    path = tmp_path / "plate.dxf"
    _drawing(path)
    rules = tmp_path / "project.json"
    rules.write_text(json.dumps({"schema": RULES["schema"], "layers": RULES["layers"]}))
    delivery = convert_dxf_to_dwg_verified(path, tmp_path / "saved")
    assert delivery["status"] == "succeeded", delivery
    dwg = Path(delivery["dwg_path"])
    before = sha256_file(dwg)
    assert main(["check-dwg-editability", str(dwg), "--rules", str(rules), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "passed"
    assert result["evidence"]["delivered_dwg_sha256"] == before == sha256_file(dwg)
