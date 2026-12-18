"""Order-specific evidence must be opt-in, reproducible and bound to this exact file."""
import hashlib
import json
from pathlib import Path

import ezdxf
import pytest

from cad_skill_core.inspection.unified_acceptance import (
    run_unified_acceptance, verify_acceptance_report_freshness,
)


def _rules(tmp_path: Path, **settings) -> Path:
    path = tmp_path / "project.json"
    path.write_text(json.dumps({"schema": "cad-drawing-quality/v1", **settings}), encoding="utf-8-sig")
    return path


def _accept(path, rules=None, **kwargs):
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    report = run_unified_acceptance(path, quality_rules=rules, run_native_delivery=False, **kwargs)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    if rules:
        quality = report["checks_by_id"]["drawing_quality"]
        assert quality["evidence"]["rules_sha256"] == hashlib.sha256(rules.read_bytes()).hexdigest()
        assert quality["evidence"]["target_sha256"] == before
    return report


def _linear(tmp_path, *, label="<>", length=100, factor=1, actual=None, unit=4):
    doc = ezdxf.new("R2010", units=unit)
    msp = doc.modelspace()
    if actual != 0:
        msp.add_line((0, 0), (length if actual is None else actual, 0))
    dim = msp.add_linear_dim(
        base=(10, 10), p1=(0, 0), p2=(length, 0), text=label, dimstyle="Standard",
        override={"dimlfac": factor, "dimdec": 2},
    )
    dim.render()
    path = tmp_path / "part.dxf"
    doc.saveas(path)
    return path


def _dimension_rules(tmp_path):
    return _rules(tmp_path, dimensions={"absolute_mm": 0.01, "relative": 0, "minimum_count": 1})


def test_reports_cannot_substitute_a_different_drawing_in_the_summary(tmp_path):
    rules = _dimension_rules(tmp_path)
    good = _linear(tmp_path)
    report = _accept(good, rules)
    assert report["status"] == "passed"
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    other = _linear(other_dir, label="95")
    failed = _accept(other, rules)
    assert failed["status"] == "failed"
    stored = tmp_path / "mixed.json"
    altered = {**report, "target_dxf": failed["target_dxf"]}
    stored.write_text(json.dumps(altered), encoding="utf-8")
    for options in ({}, {"expected_target_dxf": good}, {"expected_target_dxf": other}):
        result = verify_acceptance_report_freshness(stored, expected_quality_rules=rules, **options)
        assert not result["fresh"]
        assert "target_dxf:binding_mismatch" in result["mismatches"]
        if options.get("expected_target_dxf") == other:
            assert "target_dxf:sha256_changed" in result["mismatches"]
    state = _accept(other, rules, prior_acceptance_report=stored)
    freshness = state["checks_by_id"]["artifact_hash_freshness"]
    assert freshness["status"] == "failed"
    assert "target_dxf:binding_mismatch" in freshness["evidence"]["stale_records"][0]["mismatches"]


def test_report_target_binding_requires_consistent_metadata_and_supports_legacy(tmp_path):
    target = _linear(tmp_path)
    report = _accept(target)
    info = report["target_dxf"]
    for changed in (None, {}, {**info, "path": "wrong.dxf"}, {**info, "size": True}):
        mixed = {**report, "target_dxf": changed}
        assert not verify_acceptance_report_freshness(mixed, expected_target_dxf=target)["fresh"]
    for invalid in ([], None, {}):
        mixed = {**report, "bound_artifacts": invalid}
        assert not verify_acceptance_report_freshness(mixed, expected_target_dxf=target)["fresh"]
    # Existing light reports may record the target only once.
    for removed in ("target_dxf", "bound_artifacts"):
        legacy = {k: v for k, v in report.items() if k != removed}
        assert verify_acceptance_report_freshness(legacy, expected_target_dxf=target)["fresh"]
    # Even both summaries together cannot contradict the actual inspection.
    other_dir = tmp_path / "next"
    other_dir.mkdir()
    revised = _linear(other_dir, length=120)
    binding = _accept(revised)["target_dxf"]
    substituted = {**report, "target_dxf": binding, "bound_artifacts": {"target_dxf": binding}}
    result = verify_acceptance_report_freshness(substituted, expected_target_dxf=revised)
    assert not result["fresh"] and "artifact_hash_freshness:binding_mismatch" in result["mismatches"]


@pytest.mark.parametrize("name,status", [("fixed-mm", "passed"), ("faulty_plate", "failed"), ("fixed", "failed")])
def test_bundled_quality_example_checks_the_actual_plate(tmp_path, name, status):
    examples = Path(__file__).resolve().parents[4] / "examples"
    rules = examples / "drawing-quality.json"
    plate = examples / "public-regressions/case-01-fake-dim-wrong-geometry/inputs" / f"{name}.dxf"
    # Keep the intentionally inconsistent drawing set separate from the single-file check.
    copy = tmp_path / plate.name
    copy.write_bytes(plate.read_bytes())
    report = _accept(copy, rules)
    assert report["checks_by_id"]["drawing_quality"]["status"] == status
    assert report["status"] == status
    assert verify_acceptance_report_freshness(
        report, expected_target_dxf=copy, expected_quality_rules=rules,
    )["fresh"]
    if name == "fixed-mm":
        combined = _accept(plate, rules)
        assert combined["checks_by_id"]["drawing_quality"]["status"] == "passed"
        assert combined["checks_by_id"]["cross_drawing_set_consistency"]["status"] == "failed"
        assert combined["status"] == "failed"


@pytest.mark.parametrize("label,length,factor,actual,status", [
    ("<>", 100, 1, 100, "passed"), ("100", 100, 1, 100, "passed"),
    ("100 ±0.2", 100, 1, 100, "passed"), ("100", 50, 2, 50, "passed"),
    ("85", 100, 1, 100, "failed"), ("85", 50, 2, 50, "failed"),
    ("101", 100, 1, 100, "failed"), ("<>", 100, 1, 120, "failed"),
    ("<>", 100, 1, 0, "pending_confirmation"),
])
def test_project_dimension_truth_includes_values_and_targets(tmp_path, label, length, factor, actual, status):
    path = _linear(tmp_path, label=label, length=length, factor=factor, actual=actual)
    report = _accept(path, _dimension_rules(tmp_path))
    check = report["checks_by_id"]["drawing_quality"]
    assert report["status"] == check["status"] == status
    dim, = check["evidence"]["observations"]["dimensions"]
    assert dim["raw_text"] == label
    assert dim["dimlfac"] == factor
    assert dim["measured_geometry_value"] == 100
    if actual == 120:
        issue = next(i for i in check["evidence"]["findings"] if i["code"] == "LINEAR_DIMENSION_GEOMETRY_MISMATCH")
        assert issue["edge_handle"] != issue["handle"] and issue["delta"] == 20


def test_rule_does_not_poison_default_or_let_a_looser_order_soften_existing_checks(tmp_path):
    path = _linear(tmp_path, label="101")
    rule = _dimension_rules(tmp_path)
    for selected, status in [(None, "passed"), (rule, "failed"), (None, "passed")]:
        report = _accept(path, selected)
        assert report["status"] == status
        assert ("drawing_quality" in report["checks_by_id"]) == bool(selected)
    path = _linear(tmp_path, label="85")
    loose = _rules(tmp_path, dimensions={"absolute_mm": 50, "relative": 0})
    assert _accept(path, loose)["status"] == "failed"


@pytest.mark.parametrize("unit,length,display,status", [
    (0, 100, "100", "pending_confirmation"),
    (6, 0.1, "100", "passed"), (6, 0.1, "100.02", "failed"),
    (4, 100.004, "<>", "passed"),
])
def test_project_units_and_automatic_rounding(tmp_path, unit, length, display, status):
    path = _linear(tmp_path, length=length, label=display, factor=1000 if unit == 6 else 1, unit=unit)
    assert _accept(path, _dimension_rules(tmp_path))["status"] == status


@pytest.mark.parametrize("factor,length,unit", [(1, 100, 4), (2, 50, 4), (10, 10, 4), (2000, .05, 6)])
@pytest.mark.parametrize("delta,status", [(0.01, "passed"), (0.015, "failed")])
def test_project_dimlfac_does_not_multiply_the_order_tolerance(tmp_path, factor, length, unit, delta, status):
    path = _linear(tmp_path, label=str(100 + delta), length=length, factor=factor, unit=unit)
    check = _accept(path, _dimension_rules(tmp_path))["checks_by_id"]["drawing_quality"]
    assert check["status"] == status, check["evidence"]
    dim, = check["evidence"]["observations"]["dimensions"]
    assert dim["absolute_tolerance_display"] == pytest.approx(.01)
    assert dim["absolute_tolerance_drawing"] == pytest.approx(.01 / factor)


@pytest.mark.parametrize("delta,expected", [(0.004, "passed"), (0.008, "failed")])
def test_scale_applies_to_dimension_geometry_checks_too(tmp_path, delta, expected):
    path = _linear(tmp_path, length=50, factor=2, actual=50 + delta)
    check = _accept(path, _dimension_rules(tmp_path))["checks_by_id"]["drawing_quality"]
    assert check["status"] == expected, check["evidence"]


@pytest.mark.parametrize("settings", [
    {}, {"unknown": 1}, {"dimensions": {"absolute_mm": True, "relative": 0}},
    {"dimensions": {"absolute_mm": -1, "relative": 0}},
    {"dimensions": {"absolute_mm": 0.1, "relative": float("nan")}},
    {"model_inner_border_mm": [0, 0, 0, 5]}, {"reject_gaps_on": [""]},
    {"required_title_fields": [{"label": "图号", "value": "—"}]},
])
def test_empty_invalid_or_ambiguous_policies_are_rejected(tmp_path, settings):
    with pytest.raises(ValueError):
        _accept(_linear(tmp_path), _rules(tmp_path, **settings))


def test_duplicate_json_fields_and_report_output_alias_are_rejected(tmp_path):
    path = _linear(tmp_path)
    rules = _dimension_rules(tmp_path)
    before = rules.read_bytes()
    with pytest.raises(ValueError):
        _accept(path, rules, output_report_path=rules)
    assert rules.read_bytes() == before
    rules.write_text('{"schema":"cad-drawing-quality/v1","dimensions":{"absolute_mm":5,"absolute_mm":2,"relative":0}}')
    with pytest.raises(ValueError, match="Duplicate"):
        _accept(path, rules)


def test_rule_identity_survives_freshness_and_tampered_reports_do_not_pass(tmp_path):
    path = _linear(tmp_path)
    project = tmp_path / "order"
    project.mkdir()
    rules = _dimension_rules(project)
    report = _accept(path, rules)
    def fresh():
        return verify_acceptance_report_freshness(
            report, expected_target_dxf=path, expected_quality_rules=rules,
        )["fresh"]
    assert fresh()
    _rules(project, dimensions={"absolute_mm": 0.1, "relative": 0})
    assert not fresh()
    _dimension_rules(project)
    assert fresh()
    quality = report["checks_by_id"]["drawing_quality"]["evidence"]
    quality["rules"]["dimensions"]["absolute_mm"] = 9.0
    assert not fresh()
    quality["rules"]["dimensions"]["absolute_mm"] = 0.01
    assert fresh()
    report["checks_by_id"]["drawing_quality"]["evidence"]["rules_sha256"] = "0" * 64
    assert not fresh()


@pytest.mark.parametrize("name,code", [
    ("ok", None), ("repeat", "DUPLICATE_OVERLAPPING_ENTITY"), ("gap", "OPEN_CONTOUR_GAP"),
    ("outside", "visual_containment_violations"), ("overlap", "visual_containment_violations"),
    ("doubledim", "visual_containment_violations"), ("missinglayer", "undeclared_layer"),
    ("suspectlayer", "unexpected_entity_type"), ("badtext", "damaged_text"),
])
def test_order_specific_geometry_and_annotation_gates(tmp_path, name, code):
    doc = ezdxf.new("R2010", units=4)
    for layer in ("GEOM", "NOTE", "DIMS", "WIRE"):
        doc.layers.add(layer)
    msp = doc.modelspace()
    geometry, note = {"layer": "GEOM"}, {"layer": "NOTE", "height": 3}
    msp.add_line((20, 25), (80, 25), dxfattribs=geometry)
    msp.add_text("轴承座" + ("�" if name == "badtext" else ""), dxfattribs=note).set_placement((30, 95))
    if name == "repeat":
        msp.add_line((80, 25), (20, 25), dxfattribs=geometry)
    if name == "gap":
        for a, b in [((80, 25), (80, 55)), ((80, 55), (20, 55)), ((20, 55), (20, 25.5))]:
            msp.add_line(a, b, dxfattribs=geometry)
    if name == "outside":
        msp.add_circle((209, 45), 8, dxfattribs=geometry)
    if name == "overlap":
        msp.add_text("冲突", dxfattribs=note).set_placement((30.3, 95))
    if name == "doubledim":
        for y in (35, 35.2):
            msp.add_linear_dim(base=(20, y), p1=(20, 25), p2=(80, 25), dimstyle="Standard",
                               dxfattribs={"layer": "DIMS"}, override={"dimtxt": 3}).render()
    if name in ("missinglayer", "suspectlayer"):
        msp.add_circle((50, 55), 7, dxfattribs={"layer": "NOTE" if name == "suspectlayer" else "NOT_DECLARED"})
    path = tmp_path / "sheet.dxf"
    doc.saveas(path)
    rule = _rules(tmp_path, reject_damaged_text=True, require_declared_layers=True,
                  reject_duplicate_handles=True, layers=[{"layer": "NOTE", "allowed_types": ["TEXT", "MTEXT"]}],
                  reject_gaps_on=["GEOM"], reject_duplicates_on=["GEOM"], model_inner_border_mm=[0, 0, 210, 148])
    report = _accept(path, rule)
    quality = report["checks_by_id"]["drawing_quality"]
    assert report["status"] == quality["status"] == ("failed" if code else "passed")
    codes = {item["code"] for item in quality["evidence"]["findings"]}
    assert codes == ({code} if code else set())


@pytest.mark.parametrize("end_x,border_width,detected,project", [
    (240, 300, "failed", "passed"),  # order is more permissive
    (180, 160, "passed", "failed"),  # order is more restrictive
    (180, 300, "passed", "passed"),
    (240, 160, "failed", "failed"),
])
def test_order_and_explicit_visual_gates_keep_independent_boundaries(
    tmp_path, end_x, border_width, detected, project
):
    doc = ezdxf.new("R2010", units=4)
    for name in ("FRAME", "OUTLINE"):
        doc.layers.add(name)
    model = doc.modelspace()
    model.add_lwpolyline([(0, 0), (0, 150), (200, 150), (200, 0)], close=True,
                         dxfattribs={"layer": "FRAME"})
    model.add_line((100, 100), (end_x, 100), dxfattribs={"layer": "OUTLINE"})
    path = tmp_path / "framed.dxf"
    doc.saveas(path)
    rules = _rules(tmp_path, model_inner_border_mm=[0, 0, border_width, 200])
    assert _accept(path, visual_gate=True)["status"] == detected
    assert _accept(path, rules)["status"] == project
    redline = tmp_path / "review-only.dxf"
    report = _accept(path, rules, visual_gate=True, emit_redline_dxf_path=redline)
    checks = report["checks_by_id"]
    assert report["status"] == ("failed" if "failed" in (detected, project) else "passed")
    assert checks["visual_containment_gate"]["status"] == detected
    assert report["visual_gate"]["inner_border_mm"] == [0, 0, 200, 150]
    specific = checks["project_visual_containment_gate"]
    assert specific["status"] == checks["drawing_quality"]["status"] == project
    assert specific["evidence"]["inner_border_mm"] == [0, 0, border_width, 200]
    if project == "failed":
        assert checks["drawing_quality"]["evidence"]["findings"] == [
            {"code": "visual_containment_violations", "check_id": specific["id"]}
        ]
    emitted = [check for check in [checks["visual_containment_gate"], specific]
               if check["evidence"]["redline_diagnostic"]["emitted"]]
    assert len(emitted) == int(redline.is_file()) == int(report["status"] == "failed")
    if emitted:
        assert emitted[0]["status"] == "failed"
        assert len(ezdxf.readfile(redline).modelspace()) > len(model)


def test_explicit_visual_flag_and_order_without_coordinate_overrides_share_one_pass(tmp_path, monkeypatch):
    from cad_skill_core.inspection import visual_gate
    path = _linear(tmp_path)
    rules = _rules(tmp_path, visual_gate=True)
    run = visual_gate.run_visual_containment_gate
    calls = []

    def record(*args, **kwargs):
        calls.append(kwargs)
        return run(*args, **kwargs)

    monkeypatch.setattr(visual_gate, "run_visual_containment_gate", record)
    report = _accept(path, rules, visual_gate=True)
    assert len(calls) == 1
    assert "project_visual_containment_gate" not in report["checks_by_id"]
    assert report["checks_by_id"]["visual_containment_gate"]["status"] == report["checks_by_id"]["drawing_quality"]["status"]


def test_wire_breaks_and_different_layers_are_not_cutting_contours(tmp_path):
    doc = ezdxf.new("R2010", units=4)
    for layer in ["CUT", "WIRE"]:
        doc.layers.add(layer)
    msp = doc.modelspace()
    msp.add_circle((50, 50), 12, dxfattribs={"layer": "CUT"})
    msp.add_circle((50, 50), 12, dxfattribs={"layer": "WIRE"})
    msp.add_lwpolyline([(0, 0), (10, 0), (10, 10), (0, 10), (0, 0.5)], dxfattribs={"layer": "WIRE"})
    path = tmp_path / "controls.dxf"
    doc.saveas(path)
    assert _accept(path, _rules(tmp_path, reject_duplicates_on=["CUT"], reject_gaps_on=["CUT"]))["status"] == "passed"


@pytest.mark.parametrize("text,status", [
    ("图号  —", "failed"), ("图号：A-01", "passed"), ("图号 A-010", "failed"),
    ("图号：A-01???", "failed"), ("备件图号：A-01", "failed"),
])
def test_title_identifier_is_layout_specific_and_exact(tmp_path, text, status):
    path = tmp_path / "drawing.dxf"
    doc = ezdxf.new(units=4)
    doc.modelspace().add_text("图号 A-01")
    doc.layout().add_text(text)
    doc.saveas(path)
    rule = _rules(tmp_path, required_title_fields=[{"label": "图号", "layout": "Layout1", "value": "A-01"}])
    assert _accept(path, rule)["status"] == status


def test_attribute_title_and_unavailable_pdf_evidence(tmp_path):
    doc = ezdxf.new(units=4)
    doc.blocks.new("BORDER")
    border = doc.layout().add_blockref("BORDER", (0, 0))
    border.add_attrib("SHEET_NO", "P-003", (10, 20))
    path = tmp_path / "sheet.dxf"
    doc.saveas(path)
    settings = {"required_title_fields": [{"label": "sheet_no", "value": "P-003", "layout": "Layout1"}]}
    assert _accept(path, _rules(tmp_path, **settings))["status"] == "passed"
    report = _accept(path, _rules(tmp_path, **settings, pdf_page_count=1))
    assert report["status"] == "pending_confirmation"
    assert "verified_pdf_page_count" in report["summary"]["missing_evidence"]


@pytest.mark.parametrize("label,status", [
    ("孔径 " + r"\U+230024", "passed"), ("%%c40 ±0.2", "passed"), ("待定?", "passed"),
    ("□20×20", "passed"), ("编号???", "pending_confirmation"),
    ("锟斤拷", "failed"), ("替换�", "failed"), (r"\U+0000", "failed"),
])
def test_decoded_chinese_text_and_symbols(tmp_path, label, status):
    path = tmp_path / "text.dxf"
    doc = ezdxf.new("R2010", units=4)
    doc.modelspace().add_text(label)
    doc.saveas(path)
    report = _accept(path, _rules(tmp_path, reject_damaged_text=True))
    assert report["status"] == status


@pytest.mark.parametrize("route,flags", [
    ("acceptance", {}), ("acceptance", {"visual_gate": True}),
    ("score", {"include_unified_acceptance": True}),
])
def test_quality_rules_through_http_and_mcp_preserve_the_light_check(tmp_path, route, flags):
    from fastapi.testclient import TestClient
    from cad_skill_core.mcp import create_mcp_http_app
    path = _linear(tmp_path, label="101")
    rule = _dimension_rules(tmp_path)
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        response = client.post(f"/api/v1/tasks/{route}", json={
            "dxf_path": str(path), "quality_rules_path": str(rule),
            "run_native_delivery": False, **flags,
        })
        assert response.status_code == 200, response.text[:500]
        data = response.json()
        report = data.get("unified_acceptance", data)
        assert report["status"] == "failed"
        assert report["checks_by_id"]["drawing_quality"]["status"] == "failed"


def test_cli_quality_failure_and_path_authorization(tmp_path, capsys):
    from cad_skill_core.cli import main
    from cad_skill_core.mcp.registry import call_mcp_tool
    from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox
    ws = tmp_path / "drawings"
    ws.mkdir()
    path = _linear(ws, label="101")
    rule = _dimension_rules(tmp_path)
    assert main(["acceptance", str(path), "--quality-rules", str(rule), "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["checks_by_id"]["drawing_quality"]["status"] == "failed"
    sb = MCPWorkspaceSandbox(ws)
    for tool in ("cad_run_acceptance", "cad_score_drawing"):
        for raw in (str(rule), " ", str(path)):
            args = {"dxf_path": str(path), "quality_rules_path": raw}
            if tool == "cad_score_drawing":
                args["include_unified_acceptance"] = True
            result = call_mcp_tool(sb, tool, args)
            assert result["isError"] and result["structuredContent"]["status"] == "error"
    result = call_mcp_tool(sb, "cad_score_drawing", {
        "dxf_path": str(path), "quality_rules_path": str(_dimension_rules(ws)), "include_unified_acceptance": False,
    })
    assert result["isError"] and result["structuredContent"]["status"] == "error"


def test_quality_regression_replay_uses_the_exact_project_file(tmp_path):
    from cad_skill_core.benchmark.regression_flywheel import (
        export_acceptance_issue_to_regression_bundle, run_acceptance_regression_bundle,
    )
    revised = tmp_path / "revised"
    revised.mkdir()
    bad = _linear(tmp_path, label="101")
    good = _linear(revised, label="100")
    rules = _dimension_rules(tmp_path)
    result = export_acceptance_issue_to_regression_bundle(
        tmp_path / "regressions", case_id="tight-precision", title="尺寸示例", faulty_dxf_path=bad,
        fixed_dxf_path=good, quality_rules_path=rules, expected_failed_checks=["drawing_quality"],
    )
    assert result["passed"]
    bundle = Path(result["bundle_dir"])
    assert "--quality-rules inputs/quality-rules.json" in (bundle / "README.md").read_text(encoding="utf8")
    assert (bundle / "inputs/quality-rules.json").read_bytes() == rules.read_bytes()
    rules.write_text("{}", encoding="utf8")
    assert run_acceptance_regression_bundle(bundle)["passed"]
    (bundle / "inputs/quality-rules.json").write_text("{}", encoding="utf8")
    with pytest.raises(ValueError, match="hash mismatch"):
        run_acceptance_regression_bundle(bundle)


@pytest.mark.parametrize("tools,read_only,visual,expected", [
    (["cad_run_acceptance"], False, False, 200),
    (["cad_run_acceptance"], False, True, 200),
    (["cad_score_drawing"], False, False, 200),
    (["cad_score_drawing"], True, False, 200),
    (["cad_run_acceptance"], True, False, 403),
    (["cad_score_drawing"], False, True, 403),
    (["cad_inventory_dxf"], False, False, 403),
])
def test_http_acceptance_respects_a_single_authorized_entry(tmp_path, tools, read_only, visual, expected):
    from fastapi.testclient import TestClient
    from cad_skill_core.mcp import create_mcp_http_app

    path = _linear(tmp_path)
    rules = _dimension_rules(tmp_path)
    payload = {
        "dxf_path": str(path), "tier": "light", "quality_rules_path": str(rules),
        "visual_gate": visual, "run_native_delivery": False,
    }
    with TestClient(create_mcp_http_app(tmp_path, read_only=read_only, allowed_tools=tools)) as client:
        response = client.post("/api/v1/tasks/acceptance", json=payload)
        assert response.status_code == expected, response.text[:250]
        if expected == 200:
            result = response.json()
            assert "unified_acceptance" not in result
            check = result["checks_by_id"]["drawing_quality"]
            assert check["status"] == "passed"
            assert check["evidence"]["target_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
        if "cad_score_drawing" not in tools:
            score = client.post("/api/v1/tasks/score", json={
                "dxf_path": str(path), "include_unified_acceptance": True,
                "quality_rules_path": str(rules), "run_native_delivery": False,
            })
            assert score.status_code == 403


def test_quality_policy_changes_during_inspection_prevent_publication(tmp_path, monkeypatch):
    from cad_skill_core.inspection import unified_acceptance as ua
    source = _linear(tmp_path)
    rules = _dimension_rules(tmp_path)
    out = tmp_path / "result.json"
    inspect = ua.drawing_quality_check

    def change(*a, **kw):
        report = inspect(*a, **kw)
        _rules(tmp_path, dimensions={"absolute_mm": 2, "relative": 0})
        return report
    monkeypatch.setattr(ua, "drawing_quality_check", change)
    with pytest.raises(ValueError, match="quality_rules changed"):
        _accept(source, rules, output_report_path=out)
    assert not out.exists() and not out.with_suffix(".md").exists()


def test_no_implicit_coverage_claim_for_shx_or_unknown_face(tmp_path):
    doc = ezdxf.new(units=4)
    doc.styles.add("E", font="not-a-real-technical-font.shx")
    doc.modelspace().add_text("直径⌀24", dxfattribs={"style": "E"})
    path = tmp_path / "font.dxf"
    doc.saveas(path)
    assert _accept(path, _rules(tmp_path, reject_damaged_text=True))["status"] == "passed"
    report = _accept(path, _rules(tmp_path, reject_damaged_text=True, require_glyph_coverage=True))
    assert report["status"] == "pending_confirmation"
    assert "shx_glyphs_unverified" in report["summary"]["missing_evidence"]
    assert report["checks_by_id"]["drawing_quality"]["evidence"]["observations"]["font_styles"]


def test_markdown_contains_inspectable_dimension_handles_and_delta(tmp_path):
    report = _accept(_linear(tmp_path, actual=120), _dimension_rules(tmp_path))
    markdown = report["markdown_summary"]
    issue = report["checks_by_id"]["drawing_quality"]["evidence"]["findings"][0]
    assert all(term in markdown for term in (
        "项目图纸质量复核", "0.01 mm", f"#{issue['edge_handle']}", f"#{issue['handle']}", "偏差 20",
    ))
