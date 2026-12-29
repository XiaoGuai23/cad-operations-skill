"""A new task folder or failed conversion must not erase the drawing's project rules."""
import json
from pathlib import Path
import shutil

import ezdxf
import pytest

from cad_skill_core.inspection import unified_acceptance as ua
from cad_skill_core.mcp.registry import RunAcceptanceArgs, _handle_run_acceptance
from cad_skill_core.mcp.sandbox import MCPSandboxError, MCPWorkspaceSandbox
from cad_skill_core.revision.common import sha256_file
from tests.unit.cad_drivers.test_offline_delivery import offline_sheet as offline_sheet


@pytest.fixture(autouse=True)
def profile(tmp_path, monkeypatch):
    root = tmp_path / "test-profile"
    root.mkdir()
    for name in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(root))
    assert Path.home().resolve() == root.resolve()
    return root / ".cad-operations" / "evidence" / "project-rules"


def test_failed_order_blocks_new_mcp_tasks_and_retires_old_downloads(offline_sheet, profile):
    source, rules, calls = offline_sheet
    sandbox = MCPWorkspaceSandbox(workspace_root=source.parent)

    def review(**kwargs):
        args = RunAcceptanceArgs(dxf_path=str(source), tier="delivery", driver_preference="opensource", **kwargs)
        return _handle_run_acceptance(sandbox, args)[0]

    old = review()
    assert old["delivery_allowed"]
    products = [a["name"] for a in old["artifacts"] if a.get("artifact_role") == "delivery"]
    assert {Path(name).suffix for name in products} == {".dwg", ".pdf"}
    for name in products:
        assert sandbox.resolve_task_artifact(old["task_id"], name).is_file()
    order = json.loads(rules.read_text(encoding="utf-8"))
    order["layers"][0]["minimum_counts"]["dimension"] = 3
    rules.write_text(json.dumps(order), encoding="utf-8")
    failed = review(editability_rules_path=str(rules))
    assert failed["checks_by_id"]["project_editability"]["status"] == "failed"
    assert not failed["delivery_allowed"]
    for name in products:
        with pytest.raises(MCPSandboxError, match="outdated drawing"):
            sandbox.resolve_task_artifact(old["task_id"], name)
    attempts = list(calls)
    omitted = review()
    assert "retained_requirement:editability_rules" in omitted["summary"]["missing_evidence"]
    weaker = source.parent / "renamed.json"
    order["layers"][0]["minimum_counts"]["dimension"] = 2
    weaker.write_text(json.dumps(order), encoding="utf-8")
    lowered = review(editability_rules_path=str(weaker), supersede_stale_acceptance=True)
    assert not lowered["delivery_allowed"] and calls == attempts
    assert len({r["task_id"] for r in (old, failed, omitted, lowered)}) == 4
    entry, = profile.glob("*/*.json")
    text = entry.read_text(encoding="utf-8")
    assert not any(label in text for label in ('"DIM"', source.name, rules.name))
    entry.write_text(text.replace('"rules"', '"removed"'), encoding="utf-8")
    assert "intact_project_rule_history" in review()["summary"]["missing_evidence"]
    assert calls == attempts


def test_quality_scope_survives_source_replacement_but_is_not_shared_by_new_projects(offline_sheet):
    source, _, calls = offline_sheet
    quality = source.parent / "quality.json"
    quality.write_text(json.dumps({"schema": "cad-drawing-quality/v1", "pdf_page_count": 9}), encoding="utf-8")

    def review(drawing, dest, **kwargs):
        return ua.run_unified_acceptance(
            drawing, tier="delivery", delivery_output_dir=source.parent / dest,
            run_native_delivery=True, driver_preference="opensource", **kwargs,
        )

    initial = review(source, "first", quality_rules=quality)
    assert initial["checks_by_id"]["drawing_quality"]["status"] == "failed"
    attempted = list(calls)
    doc = ezdxf.readfile(source)
    doc.header["$FINGERPRINTGUID"] = "{74626D48-C941-45A1-ABF1-E4E2444B8B00}"
    tmp = source.with_name("replacement.dxf")
    doc.saveas(tmp)
    tmp.replace(source)
    retried = review(source, "other", supersede_stale_acceptance=True)
    assert "retained_requirement:quality_rules" in retried["summary"]["missing_evidence"]
    assert not retried["delivery_allowed"] and attempted == calls
    another = source.parent / "independent" / source.name
    another.parent.mkdir()
    shutil.copyfile(source, another)
    assert review(another, "new-project")["delivery_allowed"]


def test_light_quality_trial_does_not_set_a_formal_order(offline_sheet, profile):
    source, _, _ = offline_sheet
    quality = source.parent / "quality.json"
    quality.write_text(json.dumps({"schema": "cad-drawing-quality/v1", "pdf_page_count": 9}), encoding="utf-8")
    ua.run_unified_acceptance(source, tier="light", quality_rules=quality)
    assert not profile.exists()
    assert ua.run_unified_acceptance(
        source, tier="delivery", delivery_output_dir=source.parent / "release",
    )["delivery_allowed"]


def test_retry_version_cannot_escape_the_tasks_quality_contract(offline_sheet):
    source, _, calls = offline_sheet
    output = source.parent / "job" / "output"
    output.mkdir(parents=True)
    policy = source.parent / "quality.json"
    policy.write_text(json.dumps({"schema": "cad-drawing-quality/v1", "pdf_page_count": 9}), encoding="utf-8")

    def review(name, **kwargs):
        target = output / (name + ".dxf")
        shutil.copyfile(source, target)
        return ua.run_unified_acceptance(
            target, tier="delivery", delivery_output_dir=source.parent / name,
            supersede_stale_acceptance=True, **kwargs,
        )

    assert not review("drawing", quality_rules=policy)["delivery_allowed"]
    attempted = list(calls)
    for version in ("drawing-v2", "drawing-v12"):
        retry = review(version)
        assert not retry["delivery_allowed"]
        assert "retained_requirement:quality_rules" in retry["summary"]["missing_evidence"]
    assert attempted == calls
    assert review("unrelated-v2")["delivery_allowed"]


def test_independent_new_checks_survive_a_failed_retry(offline_sheet):
    source, rules, calls = offline_sheet

    def review(name, **options):
        return ua.run_unified_acceptance(
            source, tier="delivery", delivery_output_dir=source.parent / name,
            supersede_stale_acceptance=True, **options,
        )

    assert review("initial", editability_rules=rules)["delivery_allowed"]
    previous = list(calls)
    failed = review("require-set", require_drawing_set=True)
    assert "retained_requirement:editability_rules" in failed["summary"]["missing_evidence"]
    assert "drawing_set_manifest" in failed["summary"]["missing_evidence"]
    again = review("restored-rules", editability_rules=rules)
    assert "retained_requirement:acceptance_checks" in again["summary"]["missing_evidence"]
    assert not again["delivery_allowed"] and calls == previous


@pytest.mark.parametrize("requested", [
    {"expected_gear_sections": 2},
    {"require_drawing_set": True},
    {"require_comment_ledger": True},
    {"visual_gate": True},
    {"post_conditions": [{"check": "circle_exists_at", "center": [8, 9], "diameter": 7}]},
])
def test_explicit_checks_cannot_be_dropped_between_delivery_attempts(offline_sheet, requested):
    source, _, calls = offline_sheet

    def review(folder, **kwargs):
        return ua.run_unified_acceptance(
            source, tier="delivery", delivery_output_dir=source.parent / folder,
            supersede_stale_acceptance=True, **kwargs,
        )

    initial = review("with", **requested)
    if initial["delivery_allowed"]:
        assert ua.verify_acceptance_report_freshness(initial, expected_target_dxf=source)["fresh"]
    attempts = list(calls)
    for folder, options in [("without", {}), ("weaker", {"expected_gear_sections": 1})]:
        retry = review(folder, **options)
        assert not retry["delivery_allowed"]
        assert "retained_requirement:acceptance_checks" in retry["summary"]["missing_evidence"]
    assert attempts == calls
    assert "retained_requirement:acceptance_checks" not in review("restored", **requested)["summary"]["missing_evidence"]


def test_explicit_spec_cannot_be_lost_after_a_failed_delivery(offline_sheet):
    source, _, calls = offline_sheet
    spec = source.parent / "approved-contract.json"
    feature = {"kind": "CIRCLE", "center": [50, 30], "radius": 10, "count": 2}
    original = {"minimum_dimensions": 3, "minimum_score": 80, "features": [feature],
                "required_measurements": [100, 100]}

    def review(folder, contract=None):
        options = {}
        if contract is not None:
            spec.write_text(json.dumps({"sheet_contract": contract}), encoding="utf-8")
            options["drawing_spec_path"] = spec
        return ua.run_unified_acceptance(
            source, tier="delivery", delivery_output_dir=source.parent / folder,
            run_native_delivery=True, supersede_stale_acceptance=True, **options,
        )

    initial = review("first", original)
    assert not initial["delivery_allowed"] and not calls
    assert "MISSING_DIMENSIONS" in {i["code"] for i in initial["workflow"]["issues"]}
    for index, changed in enumerate((
        None, {"minimum_dimensions": 2}, {"minimum_score": 70}, {"features": []},
        {"features": [dict(feature, count=1)]}, {"required_measurements": [100]},
    )):
        result = review(f"retry-{index}", None if changed is None else {**original, **changed})
        assert "retained_requirement:drawing_spec" in result["summary"]["missing_evidence"]
        assert not result["delivery_allowed"] and not calls


def test_completion_with_more_obligations_preserves_the_order(offline_sheet):
    source, _, calls = offline_sheet
    spec = source.parent / "approved.json"
    contract = {"minimum_dimensions": 1, "features": [{"kind": "circle", "center": [50, 30], "radius": 10}]}

    def review(readiness):
        spec.write_text(json.dumps({"validation": {"readiness": readiness},
                                    "geometry": {"parameters": {"sheet_contract": contract}}}), encoding="utf-8")
        return ua.run_unified_acceptance(
            source, tier="delivery", drawing_spec_path=spec, delivery_output_dir=source.parent / readiness,
            run_native_delivery=True, supersede_stale_acceptance=True,
        )

    assert not review("incomplete")["delivery_allowed"] and not calls
    contract.update(minimum_dimensions=2, required_measurements=[100])
    approved = review("fit_ready")
    assert approved["delivery_allowed"], approved["summary"]
    assert ua.verify_acceptance_report_freshness(approved, expected_target_dxf=source)["fresh"]


def test_a_failed_dimension_baseline_cannot_be_dropped_or_replaced(offline_sheet):
    source, _, calls = offline_sheet
    baseline = source.parent / "required.dxf"
    doc = ezdxf.readfile(source)
    doc.modelspace().query("DIMENSION")[0].translate(0, 10, 0)
    doc.saveas(baseline)
    original = ua.run_unified_acceptance(
        source, tier="delivery", dimension_baseline=baseline, delivery_output_dir=source.parent / "initial",
    )
    assert original["checks_by_id"]["sheet_references"]["status"] == "failed" and not calls
    baseline.write_bytes(source.read_bytes() + b"\n")
    for path in (None, baseline):
        report = ua.run_unified_acceptance(
            source, tier="delivery", dimension_baseline=path, delivery_output_dir=source.parent / "retry",
            supersede_stale_acceptance=True,
        )
        assert "retained_requirement:dimension_baseline" in report["summary"]["missing_evidence"]
        assert not report["delivery_allowed"] and not calls


def test_failed_wall_criterion_can_be_corrected_but_not_deleted(offline_sheet):
    source, _, calls = offline_sheet
    spec = source.parent / "wall.json"
    data = {"project": {"drawing_type": "part", "discipline": "mechanical"},
            "geometry": {"parameters": {"part_family": "plate"}}}

    def review(folder, **settings):
        spec.write_text(json.dumps({**data, **settings}), encoding="utf-8")
        return ua.run_unified_acceptance(source, tier="delivery", drawing_spec_path=spec,
                                         delivery_output_dir=source.parent / folder, supersede_stale_acceptance=True)

    first = review("thin", wall_thickness_mm=0.5)
    assert first["workflow"]["inspection"]["dfm"]["status"] == "failed"
    omitted = review("undeclared")
    assert "retained_requirement:drawing_spec" in omitted["summary"]["missing_evidence"] and not calls
    assert review("corrected", wall_thickness_mm=5)["delivery_allowed"]


def test_automatic_reference_map_survives_retries_and_allows_a_corrected_dxf(offline_sheet):
    from matplotlib import get_data_path

    source, _, calls = offline_sheet
    reference = source.parent / "reference.dxf"
    mapping = source.parent / "reference-map.json"
    shutil.copyfile(source, reference)
    drawing = ezdxf.readfile(source)
    hole = drawing.modelspace().query("CIRCLE")[0]
    hole.dxf.radius = 9
    drawing.saveas(source)
    selector = {"handle": hole.dxf.handle}
    font = source.parent / "DejaVuSans.ttf"
    shutil.copyfile(Path(get_data_path()) / "fonts" / "ttf" / font.name, font)
    fonts = {"OpenSansCondensed-Light": str(font), "Standard": str(font)}
    parameter = {"id": "radius", "current": selector, "reference": selector, "measure": "radius",
                 "mode": "preserve_current", "current_expected": 10, "tolerance": 0.001}
    bounds = [30, 10, 70, 50]
    data = {"schema": "cad-reference-map/v1", "units": "mm", "current_sha256": sha256_file(source),
            "reference_sha256": sha256_file(reference), "parameters": [parameter],
            "font_maps": {"current": fonts, "reference": fonts},
            "regions": [{"id": "hole", "current_bounds": bounds, "reference_bounds": bounds, "mode": "depiction"}]}

    def review(folder, args=None):
        return ua.run_unified_acceptance(source, tier="delivery", drawing_spec_path=args,
                                         delivery_output_dir=source.parent / folder, supersede_stale_acceptance=True)

    mapping.write_text(json.dumps(data), encoding="utf-8")
    assert review("wrong")["workflow"]["reference"]["status"] == "needs_update"
    mapping.rename(source.parent / "archived.json")
    assert "retained_requirement:reference_mapping" in review("omitted")["summary"]["missing_evidence"]
    changed = {**data, "parameters": [dict(parameter, tolerance=2)]}
    mapping.write_text(json.dumps(changed), encoding="utf-8")
    assert "retained_requirement:reference_mapping" in review("relaxed")["summary"]["missing_evidence"]
    assert not calls

    hole.dxf.radius = 10
    drawing.saveas(source)
    data["current_sha256"] = sha256_file(source)
    mapping.write_text(json.dumps(data), encoding="utf-8")
    approval = source.parent / "review.json"
    approval.write_text(json.dumps({
        "status": "approved", "reviewer": "test", "current_sha256": sha256_file(source),
        "reference_sha256": sha256_file(reference), "mapping_sha256": sha256_file(mapping),
    }), encoding="utf-8")
    spec = source.parent / "verified.json"
    spec.write_text(json.dumps({"reference_comparison": {
        "reference": reference.name, "mapping": mapping.name, "approval": approval.name,
    }}), encoding="utf-8")
    released = review("corrected", spec)
    assert released["delivery_allowed"], released["summary"]
    assert ua.verify_acceptance_report_freshness(released, expected_target_dxf=source)["fresh"]
