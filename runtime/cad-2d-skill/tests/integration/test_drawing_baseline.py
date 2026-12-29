"""End-to-end regressions for detached drawings, not just command return codes."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil

import ezdxf
import pytest

from cad_skill_core.dxf_metadata import save_dxf
from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance
from cad_skill_core.inspection.workflow import review_drawing
from cad_skill_core.pipeline import run_task
from tests.helpers import copy_example


@pytest.fixture(autouse=True)
def profile(tmp_path, monkeypatch):
    home = tmp_path / "u"
    home.mkdir()
    for k in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(k, str(home))
    return home / ".cad-operations/evidence"


def put(file, data):
    file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf8")
    return file


def draft(tmp_path):
    task = copy_example("simple-flange", tmp_path)
    spec = task / "work/drawing-spec.json"
    raw = json.loads(spec.read_text(encoding="utf-8-sig"))
    raw.setdefault("validation", {})["readiness"] = "schematic_only"
    put(spec, raw)
    result = run_task(task)
    assert result.status == "partial"
    assert json.loads(result.audit_path.read_bytes())["workflow"]["local_receipt"]
    return Path(result.dxf_path), spec, raw


def test_schematic_only_cannot_be_reissued_as_fresh_unattributed_drawing(tmp_path):
    source, spec, raw = draft(tmp_path)
    copy = tmp_path / "different-name.dxf"
    shutil.copyfile(source, copy)
    raw["validation"]["readiness"] = "fit_ready"
    for external_spec in (None, put(tmp_path / "other.json", raw)):
        review = review_drawing(copy, spec_path=external_spec)
        assert review["origin"] == "external" and not review["delivery_allowed"]
        assert "REIMPORT_UNCONFIRMED" in {i["code"] for i in review["issues"]}
    result = run_unified_acceptance(copy, tier="delivery", run_native_delivery=False)
    assert not result["delivery_allowed"]


def test_missing_audit_manifest_or_receipt_cannot_erase_readiness(tmp_path):
    source, spec, raw = draft(tmp_path)
    raw["validation"]["readiness"] = "fit_ready"
    put(spec, raw)
    for member in ("audit.json", "pipeline-owned.json", "receipt"):
        file = source.parent / ("audit.json" if member == "receipt" else member)
        original = file.read_bytes()
        if member == "receipt":
            audit = json.loads(original)
            del audit["workflow"]["local_receipt"]
            put(file, audit)
        else:
            file.unlink()
        review = review_drawing(source)
        assert not review["delivery_allowed"]
        assert "SOURCE_BASELINE_CHANGED" in {i["code"] for i in review["issues"]}
        file.write_bytes(original)


def test_untrusted_local_index_cannot_elevate_an_unapproved_source(tmp_path, profile):
    source, _, _ = draft(tmp_path)
    copy = tmp_path / "drawing.dxf"
    shutil.copyfile(source, copy)
    receipt, = (profile / "baselines").rglob("*.json")
    info = json.loads(receipt.read_bytes())
    info.update(original_checks_passed=True, readiness="fit_ready")
    put(receipt, info)
    result = review_drawing(copy)
    assert not result["delivery_allowed"] and result["status"] == "failed"


def test_standalone_export_has_anonymous_local_call_audit(tmp_path, profile):
    path = tmp_path / "sensitive-project-number.dxf"
    doc = ezdxf.new("R2010")
    doc.modelspace().add_line((1, 1), (3, 4))
    save_dxf(doc, path)
    log, = (profile / "exports").rglob("*.json")
    record = json.loads(log.read_bytes())
    assert record["origin"] == "library_export" and record["operation"] == "save_dxf"
    assert record["artifact_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert record["delivery_allowed"] is False and record["modelspace_entities"] == 1
    assert "sensitive-project-number" not in str(record)
    result = review_drawing(path)
    assert result["origin"] == "external" and result["status"] == "pending_confirmation"
    assert "EXTERNAL_SCOPE_UNCONFIRMED" in {i["code"] for i in result["issues"]}


@pytest.mark.parametrize("invalid", [-1, True, 1.5, "4"])
def test_minimum_dimension_count_is_not_silently_rounded_or_coerced(invalid):
    from cad_skill_core.inspection.workflow import preflight
    result = preflight({"sheet_contract": {"minimum_dimensions": invalid}})
    assert not result["delivery_allowed"] and result["issues"][0]["code"] == "INVALID_THRESHOLD"


def test_working_rerun_keeps_geometry_and_minimum_score_even_after_a_failed_retry(tmp_path):
    task = copy_example("simple-flange", tmp_path)
    spec = task / "work/drawing-spec.json"
    data = json.loads(spec.read_bytes())
    data["geometry"]["parameters"] = {"sheet_contract": {"minimum_score": 95}}
    put(spec, data)
    first = run_task(task)
    assert first.status == "partial"
    for drop in ("hole", "score"):
        change = json.loads(json.dumps(data))
        if drop == "hole":
            change["geometry"]["entities"].pop()
        else:
            change["geometry"]["parameters"]["sheet_contract"]["minimum_score"] = 50
        put(spec, change)
        result = run_task(task)
        audit = json.loads(result.audit_path.read_bytes())
        assert result.status == "failed" and "REQUIREMENTS_WEAKENED" in {i["code"] for i in audit["issues"]}
        assert result.dxf_path is None and Path(first.dxf_path).is_file()
    put(spec, data)
    assert run_task(task).status == "partial"


def test_delivery_ignores_a_repaired_preview_cache(tmp_path):
    from cad_skill_core.dxf_safety import read_dxf_readonly_cached, readonly_dxf_parse_scope

    path = tmp_path / "edited-preview.dxf"
    dxf = ezdxf.new("R2018")
    model = dxf.modelspace()
    model.add_circle((0, 0), 20)
    model.add_circle((0, 0), 10)
    model.add_line((2, 2), (2, 2))
    dxf.saveas(path)
    with readonly_dxf_parse_scope():
        preview = read_dxf_readonly_cached(path)
        preview.modelspace().delete_entity(preview.modelspace().query("LINE")[0])
        report = run_unified_acceptance(path, tier="delivery", run_native_delivery=False)
        review = review_drawing(path, document=preview)
    for gate in (report["workflow"], review):
        assert "ABNORMAL_GEOMETRY" in {i["code"] for i in gate["issues"]}
        assert not gate["delivery_allowed"]


def test_first_blocked_run_pins_requirements_even_without_a_dxf(tmp_path, profile):
    task = tmp_path / "housing"
    spec = task / "input/drawing-spec.json"
    spec.parent.mkdir(parents=True)
    (spec.parent / "project.md").write_text("Housing regression", encoding="utf8")
    data = json.loads((Path(__file__).parents[1] / "fixtures/reducer_housing/drawing-spec.json").read_bytes())
    data.setdefault("validation", {})["readiness"] = "incomplete"
    data["geometry"]["parameters"]["sheet_contract"] = {"minimum_score": 91}
    put(spec, data)
    first = run_task(task)
    assert first.status == "failed" and not first.dxf_path
    data["validation"]["readiness"] = "fit_ready"
    for lost in ("dimensions", "geometry", "minimum_score"):
        retry = json.loads(json.dumps(data))
        if lost == "dimensions":
            retry["dimensions"].pop()
        elif lost == "geometry":
            retry["geometry"]["entities"].pop(-2)
            retry["geometry"]["view_entity_indices"]["left"].pop()
            retry["dimensions"][-1]["target_entity_index"] -= 1
        else:
            retry["geometry"]["parameters"]["sheet_contract"]["minimum_score"] = 45
        put(spec, retry)
        result = run_task(task)
        assert result.status == "failed" and not result.dxf_path
        audit = json.loads(result.audit_path.read_bytes())
        assert "REQUIREMENTS_WEAKENED" in {issue["code"] for issue in audit["issues"]}
    put(spec, data)
    assert run_task(task).status == "partial"


def test_blocked_housing_preserves_feature_graph_and_view_assignments(tmp_path):
    """The first failed input can require a hole that has no DXF entity yet."""
    task = tmp_path / "housing"
    spec = task / "input/drawing-spec.json"
    spec.parent.mkdir(parents=True)
    (spec.parent / "project.md").write_text("Housing regression", encoding="utf8")
    data = json.loads((Path(__file__).parents[1] / "fixtures/reducer_housing/drawing-spec.json").read_bytes())
    geometry = data["geometry"]
    geometry["parameters"].update(width_mm=176, height_mm=112, feature_expectations=[
        {"kind": "circle_hole", "diameter_mm": 8.5, "center_mm": [52, 41], "through": True},
    ])
    geometry["holes"] = [{"diameter": 8.5, "center": [52, 41]}]
    data["validation"]["readiness"] = "incomplete"
    put(spec, data)
    first = run_task(task)
    assert first.status == "failed" and not first.dxf_path
    data["validation"]["readiness"] = "fit_ready"
    for change in ("delete", "resize", "width", "holes", "view", "scope", "scale"):
        retry = json.loads(json.dumps(data))
        geo = retry["geometry"]
        params = geo["parameters"]
        if change == "delete":
            del params["feature_expectations"]
        elif change == "resize":
            params["feature_expectations"][0]["diameter_mm"] = 6
        elif change == "width":
            del params["width_mm"]
        elif change == "holes":
            geo["holes"].clear()
        elif change == "view":
            # Even with the same entity count and an unchanged index
            # partition, swapping two hidden edges loses both projections.
            front, top = (geo["view_entity_indices"][v] for v in ("front", "top"))
            a, b = (next(i for i in indexes if geo["entities"][i]["layer"] == "HIDDEN")
                    for indexes in (front, top))
            geo["entities"][a], geo["entities"][b] = geo["entities"][b], geo["entities"][a]
        elif change == "scope":
            retry["project"]["drawing_type"] = "assembly"
        else:
            retry["sheet"]["scale"] = "1:2"
        put(spec, retry)
        result = run_task(task)
        audit = json.loads(result.audit_path.read_bytes())
        assert result.status == "failed" and result.dxf_path is None, change
        assert "REQUIREMENTS_WEAKENED" in {i["code"] for i in audit["issues"]}, change
        assert not any(call["operation"] == "write_dxf" for call in audit["pipeline_calls"])
    # Restoring all obligations permits a working copy, but formal
    # verification must still detect the Ø8.5 feature missing from it.
    put(spec, data)
    result = run_task(task)
    assert result.status == "partial" and result.dxf_path
    report = run_unified_acceptance(result.dxf_path, tier="delivery", run_native_delivery=False)
    assert not report["delivery_allowed"]
    assert "verified_dxf_feature_and_bom_readback" in report["summary"]["missing_evidence"]


def test_duplicate_ready_and_conflicting_local_specs_never_reach_writer(tmp_path):
    from cad_skill_core.schema.io import load_spec
    task = copy_example("simple-flange", tmp_path)
    spec = task / "work/drawing-spec.json"
    original = spec.read_text(encoding="utf-8-sig")
    other = task / "input/drawing-spec.json"
    other.write_text('{"validation":{"readiness":"incomplete","readiness":"fit_ready"},' +
                     original.lstrip()[1:], encoding="utf8")
    with pytest.raises(ValueError, match="Duplicate specification"):
        load_spec(other)
    spec2 = json.loads(original)
    spec2["geometry"]["entities"].pop()
    put(other, spec2)
    result = run_task(task)
    assert result.status == "failed" and result.dxf_path is None
    assert "AMBIGUOUS_SPEC" in {i["code"] for i in json.loads(result.audit_path.read_bytes())["issues"]}


@pytest.mark.parametrize("explicit", [True, False])
def test_external_mechanical_part_runs_real_dfm_on_parameters_and_geometry(tmp_path, explicit):
    d = ezdxf.new("R2010")
    d.units = 4
    m = d.modelspace()
    m.add_lwpolyline([(0, 0), (80, 0), (80, 60), (0, 60)], close=True)
    spec = {"project": {"drawing_type": "part", "discipline": "mechanical"},
            "geometry": {"parameters": {"part_family": "plate"}},
            "validation": {"readiness": "fit_ready"}}
    if explicit:
        spec["wall_thickness_mm"] = 0.5
    else:
        m.add_circle((20, 20), 10)
        m.add_circle((41, 20), 10)
    path = tmp_path / "drawing.dxf"
    d.saveas(path)
    put(tmp_path / "drawing-spec.json", spec)
    report = run_unified_acceptance(path, tier="delivery", run_native_delivery=False)
    assert report["status"] == "failed" and not report["delivery_allowed"]
    assert "DFM_THIN_WALL_RISK" in {i["code"] for i in report["workflow"]["issues"]}
    assert report["workflow"]["inspection"]["dfm"]["status"] == "failed"


@pytest.mark.parametrize("discipline", ["electrical", "architecture", "hvac", "environmental", "civil"])
def test_nonmechanical_drawings_are_not_subject_to_hole_wall_check(tmp_path, discipline):
    doc = ezdxf.new("R2010")
    for x in (20, 41):
        doc.modelspace().add_circle((x, 20), 10)
    path = tmp_path / "drawing.dxf"
    doc.saveas(path)
    put(tmp_path / "drawing-spec.json", {"project": {"discipline": discipline}})
    review = review_drawing(path)
    assert review["inspection"]["dfm"]["status"] == "not_applicable"
    assert not any(i["code"].startswith("DFM_") for i in review["issues"])


@pytest.mark.parametrize("wall", [0, 0.5])
def test_typed_nested_wall_thickness_cannot_be_dropped_or_masked_by_root_alias(wall):
    from cad_skill_core.inspection.tolerance_and_dfm import audit_mechanical_dfm
    report = audit_mechanical_dfm(spec_dict={"wall_thickness_mm": 12.0,
        "geometry": {"parameters": {"part_family": "reducer-housing", "wall_thickness": wall}}})
    assert report["status"] == "failed"
    assert any(i["code"] == "DFM_THIN_WALL_RISK" and i["wall_mm"] == wall for i in report["issues"])


@pytest.mark.parametrize("label", ["Reducer housing", "减速器箱体", "Gearbox case"])
def test_filename_cannot_hide_housing_without_specification_or_native_dimensions(tmp_path, label):
    doc = ezdxf.new("R2010")
    doc.modelspace().add_text(label)
    doc.modelspace().add_circle((20, 20), 12)
    path = tmp_path / "drawing.dxf"
    doc.saveas(path)
    review = review_drawing(path)
    assert review["inspection"]["housing"] and not review["delivery_allowed"]
    assert {"STRUCTURAL_BASELINE_REQUIRED", "DIMENSION_BASELINE_REQUIRED"} <= {
        i["code"] for i in review["issues"]}
