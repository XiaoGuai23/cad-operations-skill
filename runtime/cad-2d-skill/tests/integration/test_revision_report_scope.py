"""Read back the pre-edit scope of a version-bound revision report."""

import json
from pathlib import Path

import ezdxf
import pytest

from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance
from cad_skill_core.revision.common import sha256_file
from cad_skill_core.revision.ir_engine import execute_revision_ir
from cad_skill_core.revision.workflow import apply_revision


@pytest.fixture
def revision(tmp_path):
    doc = ezdxf.new("R2018", units=4)
    line = doc.modelspace().add_line((0, 0), (25, 0)).dxf.handle
    source = tmp_path / "source.dxf"
    doc.saveas(source)
    plan = {
        "schema": "cad-revision/v1", "units": "mm", "tolerance": 1e-7,
        "baseline_sha256": sha256_file(source),
        "operations": [{"type": "set_length", "id": "length", "target": {"handle": line},
                        "fixed": "start", "length": 45}],
    }
    return apply_revision(source, plan, tmp_path / "out")


def _accept(record, explicit_baseline=True, **kwargs):
    path = Path(record["output_path"])
    path.with_name("revision-report.json").write_text(json.dumps(record), encoding="utf-8")
    return run_unified_acceptance(
        path, baseline_dxf=record["source_path"] if explicit_baseline else None,
        run_native_delivery=False, **kwargs,
    )


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("field", ["new_sha256", "output_sha256", "after_sha256", "before_sha256"])
def test_all_recorded_versions_must_agree(revision, field, explicit):
    revision[field] = revision["output_sha256" if field == "before_sha256" else "baseline_sha256"]
    report = _accept(revision, explicit)
    assert report["status"] == "failed"
    assert report["checks_by_id"]["artifact_hash_freshness"]["status"] == "failed"
    assert report["checks_by_id"]["modification_scope_untouched"]["status"] != "passed"


@pytest.mark.parametrize("explicit", [False, True])
def test_empty_authorization_cannot_be_replaced_with_change_log(revision, explicit):
    changed = revision["authorized_handles"]
    assert changed == revision["preservation"]["changed_handles"]
    revision["authorized_handles"] = []
    check = _accept(revision, explicit)["checks_by_id"]["modification_scope_untouched"]
    assert check["status"] == "failed"
    assert check["evidence"]["unexpected_mutations"] == changed


@pytest.mark.parametrize("field", ["authorized_handles", "planned_additions", "new_sha256"])
def test_incomplete_scope_never_uses_legacy_changed_handles(revision, field):
    del revision[field]
    assert _accept(revision)["status"] != "passed"


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("explicit", [False, True])
def test_current_and_legacy_light_comparisons(revision, legacy, explicit):
    if legacy:
        for field in ("authorized_handles", "planned_additions", "new_sha256"):
            del revision[field]
    report = _accept(revision, explicit)
    assert report["status"] == "passed"
    evidence = report["checks_by_id"]["modification_scope_untouched"]["evidence"]
    assert evidence["scope_source"] == ("legacy_hash_bound_report" if legacy else "recorded_plan")
    assert _accept(revision, True, authorized_handles=[])["status"] == "failed"


def test_ir_new_digest_and_additions_need_independent_agreement(tmp_path, revision):
    source = revision["source_path"]
    record = execute_revision_ir(source, tmp_path / "ir", {"operations": [
        {"op": "add_circle_hole", "center": [50, 30], "diameter": 6, "with_centerlines": False},
    ]})
    record["source_path"] = source
    plan = record["planned_additions"]
    assert _accept(record, False)["status"] == "passed"
    assert _accept(record, authorized_handles=[], planned_additions=plan)["status"] == "passed"
    assert _accept(record, authorized_handles=[], planned_additions=[])["status"] == "failed"
    record["planned_additions"] = []
    assert _accept(record, authorized_handles=[], planned_additions=plan)["status"] == "failed"


def test_record_alone_does_not_authorize_formal_delivery(revision):
    check = _accept(revision, False, tier="delivery")["checks_by_id"]["modification_scope_untouched"]
    assert check["status"] == "pending_confirmation"
    assert "authorized_handles_or_revision_plan" in check["missing_evidence"]


@pytest.mark.parametrize("tier", ["light", "delivery"])
def test_region_never_supersedes_a_narrower_recorded_plan(revision, tier):
    options = dict(tier=tier, authorized_region_box=(-2, -2, 60, 5))
    scope = "modification_scope_untouched"
    assert _accept(revision, **options)["checks_by_id"][scope]["status"] == "passed"
    changed = revision["authorized_handles"]
    revision["authorized_handles"] = []
    check = _accept(revision, **options)["checks_by_id"][scope]
    assert check["status"] == "failed"
    assert check["evidence"]["unexpected_mutations"] == changed


def test_report_region_cannot_self_authorize_a_delivery(revision):
    revision.update(enforce_region_box_preservation=True, region_box=[-2, -2, 60, 5])
    check = _accept(revision, tier="delivery")["checks_by_id"]["modification_scope_untouched"]
    assert check["status"] == "pending_confirmation"
    assert "authorized_handles_or_revision_plan" in check["missing_evidence"]


@pytest.mark.parametrize("value", [float("inf"), float("nan"), True, None])
def test_malformed_window_does_not_expand_scope(revision, value):
    box = [-2, -2, value, 5]
    with pytest.raises(ValueError, match="four finite coordinates"):
        _accept(revision, authorized_region_box=box)
    revision.update(enforce_region_box_preservation=True, region_box=box)
    assert _accept(revision)["checks_by_id"]["artifact_hash_freshness"]["status"] == "failed"


@pytest.mark.parametrize("tier", ["light", "delivery"])
def test_an_original_handle_outside_the_supplied_window_cannot_change_color(revision, tier):
    path = Path(revision["output_path"])
    doc = ezdxf.readfile(revision["source_path"])
    doc.entitydb[revision["authorized_handles"][0]].dxf.color = 2
    doc.saveas(path)
    revision["new_sha256"] = revision["output_sha256"] = sha256_file(path)
    check = _accept(revision, tier=tier, authorized_region_box=(200, 30, 250, 70))["checks_by_id"]
    assert check["modification_scope_untouched"]["status"] == "failed"
    assert check["modification_scope_untouched"]["evidence"]["unexpected_mutations"] == revision["authorized_handles"]


@pytest.mark.parametrize("tier", ["light", "delivery"])
@pytest.mark.parametrize("plan", [None, []])
def test_authorized_handles_are_limited_to_the_window_without_a_report(tmp_path, tier, plan):
    doc = ezdxf.new("R2018", units=4)
    line = doc.modelspace().add_line((220, 32), (235, 33))
    source, target = tmp_path / "before.dxf", tmp_path / "after.dxf"
    doc.saveas(source)
    line.dxf.color = 2
    doc.saveas(target)
    key = "modification_scope_untouched"

    def check(region, handles):
        result = run_unified_acceptance(
            target, tier=tier, run_native_delivery=False, baseline_dxf=source,
            authorized_handles=handles, planned_additions=plan, authorized_region_box=region,
        )
        return result["checks_by_id"][key]

    handle = line.dxf.handle
    assert check((200, 30, 250, 70), [handle.lower()])["status"] == "passed"
    assert check((200, 30, 250, 70), [])["status"] == "failed"
    outside = check((0, 0, 20, 20), [handle])
    assert outside["status"] == "failed"
    assert outside["evidence"]["unexpected_mutations"] == [handle]


def test_a_single_string_is_not_a_sequence_of_authorized_handles(revision):
    with pytest.raises(ValueError, match="handle"):
        _accept(revision, authorized_handles="AF")
