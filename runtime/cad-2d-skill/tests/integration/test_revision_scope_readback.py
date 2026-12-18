"""Protect real pre-edit identities, including tables and paper sheets missing from vector diffs."""
from pathlib import Path
import json

import ezdxf
from fastapi.testclient import TestClient
import pytest

from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance
from cad_skill_core.mcp import create_mcp_http_app, registry
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox
from cad_skill_core.revision.common import sha256_file


def _drawing(tmp_path):
    doc = ezdxf.new("R2010", units=4)
    doc.layers.add("GEOM")
    block = doc.blocks.new("TAG")
    block.add_circle((0, 0), 3)
    msp = doc.modelspace()
    a, b = [msp.add_blockref("TAG", (x, 20), dxfattribs={"layer": "GEOM"}).dxf.handle for x in (20, 80)]
    msp.add_line((0, 0), (120, 0))
    path = tmp_path / "input.dxf"
    doc.saveas(path)
    return path, a, b


def _revision(src, handle):
    return {"dxf_path": str(src), "ir": {"operations": [
        {"op": "move_entities", "handles": [handle], "dx": 4.0, "dy": 3.0},
    ]}}


def _call(sandbox, name, args, *, error=False):
    result = registry.call_mcp_tool(sandbox, name, args, include_ui_views=False)
    assert result["isError"] == error, str(result.get("structuredContent"))[:800]
    return result["structuredContent"]


def _v1_line(tmp_path):
    doc = ezdxf.new("R2013", units=4)
    line = doc.modelspace().add_line((0, 0), (10, 0)).dxf.handle
    neighbor = doc.modelspace().add_circle((50, 50), 5).dxf.handle
    source = tmp_path / "v1-source.dxf"
    doc.saveas(source)
    plan = {"schema": "cad-revision/v1", "units": "mm", "tolerance": 1e-7,
            "baseline_sha256": sha256_file(source), "operations": [
                {"type": "set_length", "id": "length", "target": {"handle": line}, "fixed": "start", "length": 20},
            ]}
    return source, {"dxf_path": str(source), "plan": plan}, line, neighbor


def test_v1_task_scoring_cannot_overwrite_the_original_or_expand_scope(tmp_path):
    source, args, line, neighbor = _v1_line(tmp_path)
    sb = MCPWorkspaceSandbox(tmp_path)
    payload = _call(sb, "cad_revise_dxf", args)
    result = payload["revision_result"]
    assert result["authorized_handles"] == [line]
    assert result["planned_additions"] == []
    report = Path(result["output_path"]).with_name("acceptance-report.json")
    first_hash = sha256_file(report)
    task = {"task_id": payload["task_id"]}
    score = _call(sb, "cad_score_drawing", dict(task, include_unified_acceptance=True))
    assert score["unified_acceptance"]["status"] == "passed"
    rejected = _call(sb, "cad_run_acceptance", dict(task, authorized_handles=[neighbor]), error=True)
    assert rejected["checks_by_id"]["modification_scope_untouched"]["status"] == "failed"
    assert first_hash == sha256_file(report)
    doc = ezdxf.readfile(source)
    doc.entitydb[neighbor].dxf.radius = 12
    doc.saveas(source)
    _call(sb, "cad_run_acceptance", task, error=True)


def test_v1_changed_handles_grant_no_authority(tmp_path, monkeypatch):
    source, args, _, neighbor = _v1_line(tmp_path)
    execute = registry.apply_revision

    def corrupt_result(*a, **kw):
        result = execute(*a, **kw)
        path = Path(result["output_path"])
        doc = ezdxf.readfile(path)
        doc.entitydb[neighbor].dxf.radius = 15
        doc.saveas(path)
        result["new_sha256"] = result["output_sha256"] = sha256_file(path)
        result["preservation"]["changed_handles"].append(neighbor)
        path.with_name("revision-report.json").write_text(json.dumps(result), encoding="utf-8")
        return result

    monkeypatch.setattr(registry, "apply_revision", corrupt_result)
    payload = _call(MCPWorkspaceSandbox(tmp_path), "cad_revise_dxf", args, error=True)
    scope = payload["unified_acceptance"]["checks_by_id"]["modification_scope_untouched"]
    assert scope["status"] == "failed"
    assert neighbor in scope["evidence"]["unexpected_mutations"]
    assert sha256_file(source) == args["plan"]["baseline_sha256"]


def test_r12_serialization_does_not_mask_a_changed_dash_pattern(tmp_path):
    from cad_skill_core.revision.common import save_revision_candidate

    doc = ezdxf.new("R12", units=4)
    doc.header["$HANDLING"] = 0
    doc.linetypes.add("PIPE", pattern=[4.0, 3.0, -1.0])
    doc.layers.add("PIPES", linetype="PIPE")
    doc.modelspace().add_line((0, 0), (100, 0), dxfattribs={"layer": "PIPES"})
    before, serialized, altered = (tmp_path / name for name in ("a.dxf", "b.dxf", "c.dxf"))
    doc.saveas(before)
    doc = ezdxf.readfile(before)
    save_revision_candidate(doc, serialized)
    doc.linetypes.get("PIPE").setup_pattern([6.0, 4.0, -2.0])
    save_revision_candidate(doc, altered)
    for candidate, expected in ((serialized, "passed"), (altered, "failed")):
        report = run_unified_acceptance(
            candidate, baseline_dxf=before, authorized_handles=[], run_native_delivery=False,
        )
        scope = report["checks_by_id"]["modification_scope_untouched"]
        assert scope["status"] == expected, scope
        if expected == "failed":
            assert any(item["code"] == "linetype_changed" for item in scope["evidence"]["structural_changes"])


def _nl_move(src, handle):
    return {
        "dxf_path": str(src), "prompt_text": "向右移动 4，上移 3",
        "candidate_handles": [handle], "confirmed_handles": [handle],
        "structured_ir": _revision(src, handle)["ir"],
    }


@pytest.mark.parametrize("case", ["pitch", "moved_hole", "cutting_contour", "moved_pitch", "isolated"])
def test_resizing_a_bolt_preserves_only_verified_pitch_crossings(tmp_path, case):
    doc = ezdxf.new("R2010", units=4)
    doc.layers.add("CENTER")
    doc.layers.add("OUTLINE")
    msp = doc.modelspace()
    layer = "OUTLINE" if case == "cutting_contour" else "CENTER"
    pitch = msp.add_circle((0, 0), 42, dxfattribs={"layer": layer})
    centers = [(42, 0), (0, 42), (-42, 0), (0, -42)]
    holes = [msp.add_circle(p, 6, dxfattribs={"layer": "OUTLINE"}) for p in centers[:1 if case == "isolated" else 4]]
    before, after = tmp_path / "old.dxf", tmp_path / "new.dxf"
    doc.saveas(before)
    holes[0].dxf.radius = 9
    if case == "moved_hole":
        holes[0].translate(1, 0, 0)
    if case == "moved_pitch":
        pitch.translate(1, 0, 0)
    doc.saveas(after)
    report = run_unified_acceptance(
        after, baseline_dxf=before, authorized_handles=[holes[0].dxf.handle], run_native_delivery=False,
    )
    scope = report["checks_by_id"]["modification_scope_untouched"]
    assert (scope["status"] == "passed") == (case == "pitch")
    assert bool(scope["evidence"]["preserved_pitch_intersections"]) == (case == "pitch")


def test_nl_scope_uses_planned_originals_and_rechecks_their_versions(tmp_path):
    src, a, b = _drawing(tmp_path)
    original = sha256_file(src)
    sb = MCPWorkspaceSandbox(tmp_path)
    revised = _call(sb, "cad_revise_by_nl", _nl_move(src, a))
    assert revised["authorized_handles"] == [a]
    assert revised["planned_additions"] == []
    assert revised["selection_feedback"]["confirmed_handles"] == [a]
    assert revised["unified_acceptance"]["status"] == "passed"
    task = {"task_id": revised["task_id"]}
    for tool, request in (("cad_run_acceptance", task), ("cad_score_drawing", dict(task, include_unified_acceptance=True))):
        payload = _call(sb, tool, request)
        report = payload.get("unified_acceptance", payload)
        assert report["status"] == "passed"
        assert report["bound_artifacts"]["baseline_dxf"]["sha256"] == original
    narrower = _call(sb, "cad_run_acceptance", dict(task, authorized_handles=[b]), error=True)
    assert narrower["checks_by_id"]["modification_scope_untouched"]["status"] == "failed"
    assert sha256_file(src) == original
    doc = ezdxf.readfile(src)
    doc.modelspace().add_line((1, 2), (11, 12))
    doc.saveas(src)
    _call(sb, "cad_run_acceptance", task, error=True)


@pytest.mark.parametrize("defect", ["unplanned_change", "stale_hash", "missing_plan"])
def test_nl_cannot_teach_an_unverified_scope(tmp_path, monkeypatch, defect):
    src, a, b = _drawing(tmp_path)
    original = sha256_file(src)
    sb = MCPWorkspaceSandbox(tmp_path)
    execute = registry.execute_nl_region_revision

    def corrupt_result(*args, **kwargs):
        result = execute(*args, **kwargs)
        if defect == "missing_plan":
            result.pop("authorized_handles")
            return result
        candidate = Path(result["output_path"])
        doc = ezdxf.readfile(candidate)
        doc.entitydb[b].dxf.insert = (95, 20)
        doc.saveas(candidate)
        result["modified_handles"].append(b)
        if defect == "unplanned_change":
            result["new_sha256"] = sha256_file(candidate)
        return result

    monkeypatch.setattr(registry, "execute_nl_region_revision", corrupt_result)
    payload = _call(sb, "cad_revise_by_nl", _nl_move(src, a), error=True)
    if defect == "unplanned_change":
        scope = payload["unified_acceptance"]["checks_by_id"]["modification_scope_untouched"]
        assert scope["status"] == "failed"
        assert payload["selection_feedback"] is None
    assert not list(tmp_path.rglob("selection-feedback.jsonl"))
    assert sha256_file(src) == original


@pytest.mark.parametrize("change,code", [
    ("color", "layer_state_changed"), ("weight", "layer_state_changed"), ("lock", "layer_state_changed"),
    ("textstyle", "text_style_changed"), ("paper", "paperspace_entities_changed"),
    ("new_layout", "paperspace_layout_changed"), ("units", "drawing_units_changed"),
    ("dimstyle", "dimstyle_changed"), ("linetype", "linetype_changed"), ("ltscale", "drawing_scale_changed"),
])
def test_model_authority_never_allows_sheet_or_table_changes(tmp_path, change, code):
    source, first, second = _drawing(tmp_path)
    doc = ezdxf.readfile(source)
    if change == "color":
        doc.layers.get("GEOM").color = 5
    elif change == "weight":
        doc.layers.get("GEOM").dxf.lineweight = 50
    elif change == "lock":
        doc.layers.get("GEOM").lock()
    elif change == "textstyle":
        doc.styles.get("Standard").dxf.font = "other.ttf"
    elif change == "paper":
        doc.layout().add_line((0, 0), (1, 1))
    elif change == "new_layout":
        doc.layouts.new("装配图")
    elif change == "dimstyle":
        doc.dimstyles.get("Standard").dxf.dimlfac = 5
    elif change == "linetype":
        doc.linetypes.add("OTHER", pattern=[1.2, .6, -.6])
    elif change == "ltscale":
        doc.header["$LTSCALE"] = 20.0
    else:
        doc.units = 6
    target = tmp_path / "candidate.dxf"
    doc.saveas(target)
    for scope in (None, [], [first, second]):
        report = run_unified_acceptance(target, baseline_dxf=source, authorized_handles=scope)
        check = report["checks_by_id"]["modification_scope_untouched"]
        assert check["status"] == ("pending_confirmation" if scope is None else "failed")
        assert code in {c["code"] for c in check["evidence"]["structural_changes"]}


@pytest.mark.parametrize("mode", ["dry", "write"])
@pytest.mark.parametrize("constraint", ["candidate", "authorized", "empty", "region", "conflicting_sha"])
def test_wrong_target_is_stopped_before_publication(tmp_path, mode, constraint):
    src, a, b = _drawing(tmp_path)
    original = sha256_file(src)
    args = dict(_revision(src, a), expected_sha256=original, dry_run=mode == "dry")
    if constraint == "candidate":
        args["candidate_handles"] = [b]
    elif constraint == "authorized":
        args.update(candidate_handles=[a, b], authorized_handles=[b])
    elif constraint == "empty":
        args["authorized_handles"] = []
    elif constraint == "region":
        args["region_box"] = [70, 10, 90, 30]
    else:
        args["ir"]["baseline_sha256"] = "0" * 64
    sb = MCPWorkspaceSandbox(tmp_path)
    _call(sb, "cad_apply_revision_ir", args, error=True)
    assert sha256_file(src) == original
    assert not list(tmp_path.rglob("revised.dxf"))


def test_ir_task_rechecks_bound_files_without_trusting_the_diff(tmp_path):
    src, a, b = _drawing(tmp_path)
    original = sha256_file(src)
    sb = MCPWorkspaceSandbox(tmp_path)
    args = dict(_revision(src, a), candidate_handles=[a, b], authorized_handles=[a])
    dry = _call(sb, "cad_apply_revision_ir", dict(args, dry_run=True))
    assert dry["ir"]["baseline_sha256"] == original and dry["authorized_handles"] == [a]
    assert dry["baseline_source"] == "snapshot"
    revised = _call(sb, "cad_apply_revision_ir", dict(args, ir=dry["ir"]))
    assert revised["authorized_handles"] == [a]
    assert revised["candidate_handles"] == [a, b]
    assert revised["unified_acceptance"]["status"] == "passed"
    path = Path(revised["output_path"])
    witness = path.with_name("acceptance-report.json")
    first_hash = sha256_file(witness)
    task = {"task_id": revised["task_id"]}
    for tool, request in (("cad_run_acceptance", task), ("cad_score_drawing", dict(task, include_unified_acceptance=True))):
        result = _call(sb, tool, request)
        report = result.get("unified_acceptance", result)
        assert report["status"] == "passed"
        assert report["target_dxf"]["sha256"] == sha256_file(path)
        assert report["bound_artifacts"]["baseline_dxf"]["sha256"] == original
    # An explicit narrower authorization must win over the task's recorded one.
    rejected = _call(sb, "cad_run_acceptance", dict(task, authorized_handles=[b]), error=True)
    assert rejected["checks_by_id"]["artifact_hash_freshness"]["status"] == "passed"
    assert rejected["checks_by_id"]["modification_scope_untouched"]["status"] == "failed"
    _call(sb, "cad_run_acceptance", dict(task, artifact_name="drawing.dxf"), error=True)
    assert sha256_file(witness) == first_hash
    assert sha256_file(src) == original
    doc = ezdxf.readfile(path)
    doc.entitydb[b].dxf.insert = (90, 25)
    doc.saveas(path)
    _call(sb, "cad_run_acceptance", task, error=True)


@pytest.mark.parametrize("visual", [False, True])
def test_http_default_ir_artifact_and_explicit_paths(tmp_path, visual):
    src, a, _ = _drawing(tmp_path)
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        task = client.post("/api/v1/tasks/revise-ir", json=dict(_revision(src, a), authorized_handles=[a]))
        assert task.status_code == 200, task.text[:500]
        args = {"task_id": task.json()["task_id"], "visual_gate": visual}
        result = client.post("/api/v1/tasks/acceptance", json=args)
        assert result.status_code == 200, result.text[:500]
        data = result.json()
        assert data.get("unified_acceptance", data)["status"] == "passed"
        wrong = client.post("/api/v1/tasks/acceptance", json=dict(args, artifact_name="missing.dxf"))
        assert wrong.status_code >= 400


def test_readback_cannot_self_authorize_surprise_changes(tmp_path, monkeypatch):
    src, a, b = _drawing(tmp_path)
    sb = MCPWorkspaceSandbox(tmp_path)
    execute = registry.execute_revision_ir

    def corrupt_result(*args, **kwargs):
        result = execute(*args, **kwargs)
        candidate = Path(result["output_path"])
        changed = ezdxf.readfile(candidate)
        changed.entitydb[b].dxf.insert = (95, 20)
        changed.saveas(candidate)
        result["modified_handles"].append(b)
        result["new_sha256"] = sha256_file(candidate)
        return result

    monkeypatch.setattr(registry, "execute_revision_ir", corrupt_result)
    result = _call(sb, "cad_apply_revision_ir", _revision(src, a), error=True)
    check = result["unified_acceptance"]["checks_by_id"]["modification_scope_untouched"]
    assert check["status"] == "failed"
    assert b in check["evidence"]["unexpected_mutations"]


def test_new_handles_have_to_match_prepared_addition_counts(tmp_path):
    src, _, _ = _drawing(tmp_path)
    sb = MCPWorkspaceSandbox(tmp_path)
    result = _call(sb, "cad_apply_revision_ir", {
        "dxf_path": str(src), "authorized_handles": [],
        "ir": {"operations": [{"op": "add_circle_hole", "center": [55, 50], "diameter": 8}]},
    })
    assert result["baseline_source"] == "checkpoint"
    assert result["planned_additions"]
    check = result["unified_acceptance"]["checks_by_id"]["modification_scope_untouched"]
    assert check["status"] == "passed"
    assert set(check["evidence"]["verified_new_handles"]) == set(result["added_handles"])
    for plan in ([], [{"dxftype": "CIRCLE", "layer": "OTHER", "count": 1}]):
        report = run_unified_acceptance(result["output_path"], baseline_dxf=src, authorized_handles=[], planned_additions=plan)
        scope = report["checks_by_id"]["modification_scope_untouched"]
        assert scope["status"] == "failed" and scope["evidence"]["addition_mismatches"]
    prior = _call(sb, "cad_run_acceptance", {"task_id": result["task_id"]})
    assert prior["status"] == "passed"
    explicit = _call(sb, "cad_run_acceptance", {"task_id": result["task_id"], "authorized_handles": []})
    assert explicit["status"] == "passed"
    with pytest.raises(ValueError, match="only dxftype"):
        run_unified_acceptance(result["output_path"], baseline_dxf=src, authorized_handles=[],
                               planned_additions=[dict(result["planned_additions"][0], center=[8, 9])])


@pytest.mark.parametrize("case", ["other_file", "wrong_hash", "no_hash", "failed_report"])
def test_sibling_or_unverified_diff_cannot_grant_scope(tmp_path, case):
    src, first, _ = _drawing(tmp_path)
    doc = ezdxf.readfile(src)
    doc.entitydb[first].dxf.insert = (22, 25)
    target = tmp_path / "candidate.dxf"
    doc.saveas(target)
    entry = {
        "source_path": str(src), "baseline_sha256": sha256_file(src),
        "output_path": "other.dxf" if case == "other_file" else str(target),
        "preservation": {"changed_handles": [first]},
        "status": "failed" if case == "failed_report" else "passed",
    }
    if case != "no_hash":
        entry["output_sha256"] = "a" * 64 if case == "wrong_hash" else sha256_file(target)
    (tmp_path / "revision-report.json").write_text(json.dumps(entry), encoding="utf-8")
    report = run_unified_acceptance(target, baseline_dxf=src)
    assert report["status"] != "passed"
    assert report["checks_by_id"]["modification_scope_untouched"]["status"] != "passed"


def test_required_baseline_is_not_satisfied_by_standalone_evidence(tmp_path):
    from cad_skill_core.inspection.unified_acceptance import verify_acceptance_report_freshness

    src, _, _ = _drawing(tmp_path)
    standalone = run_unified_acceptance(src)
    result = verify_acceptance_report_freshness(standalone, expected_target_dxf=src, expected_baseline_dxf=src)
    assert not result["fresh"] and "baseline_dxf:missing_binding" in result["mismatches"]
