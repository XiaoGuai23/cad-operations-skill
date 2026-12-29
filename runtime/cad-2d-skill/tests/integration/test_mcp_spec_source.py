"""The same spec_path can create many MCP task IDs, but it is still one design."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil

from matplotlib import get_data_path
import pytest

from cad_skill_core.inspection.workflow import review_drawing
from cad_skill_core.mcp.registry import call_mcp_tool
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox
from tests.helpers import copy_example


def write(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def project(tmp_path, monkeypatch):
    home = tmp_path / "profile"
    home.mkdir()
    for var in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(var, str(home))
    root = tmp_path / "approved"
    root.mkdir()
    source = copy_example("simple-flange", root) / "work" / "drawing-spec.json"
    sandbox = MCPWorkspaceSandbox(tmp_path / "studio", allowed_read_roots=[root])
    return source, sandbox


def generate(sandbox, path, *, validate=False):
    tool = "cad_validate_spec" if validate else "cad_generate_mechanical_2d"
    reply = call_mcp_tool(sandbox, tool, {"spec_path": str(path)})
    return reply["structuredContent"]


def blocked(report, code):
    assert report["status"] == "blocked_by_spec_validation", report.get("error")
    assert not report["delivery_allowed"] and not report.get("artifacts")
    assert code in {i["code"] for i in report["preflight"]["issues"]}


def drawing(report):
    assert report["status"] == "partial", report.get("error")
    return next(Path(row["path"]) for row in report["artifacts"] if row["name"] == "drawing.dxf")


def test_delivery_duties_follow_the_verified_spec_across_mcp_task_ids(project):
    from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance

    path, sandbox = project
    first = drawing(generate(sandbox, path))
    a = run_unified_acceptance(
        first, tier="delivery", run_native_delivery=False, require_drawing_set=True,
    )
    assert "drawing_set_manifest" in a["summary"]["missing_evidence"]
    second = drawing(generate(sandbox, path))
    assert first.parent != second.parent
    b = run_unified_acceptance(
        second, tier="delivery", run_native_delivery=False, supersede_stale_acceptance=True,
    )
    assert "retained_requirement:acceptance_checks" in b["summary"]["missing_evidence"]
    assert b["status"] == "failed"
    separate = path.parent / "independent.json"
    shutil.copyfile(path, separate)
    c = run_unified_acceptance(
        drawing(generate(sandbox, separate)), tier="delivery", run_native_delivery=False,
    )
    assert "retained_requirement:acceptance_checks" not in c["summary"]["missing_evidence"]


def test_retry_keeps_requirements_from_the_first_incomplete_input(project):
    path, sandbox = project
    raw = json.loads((Path(__file__).parents[1] / "fixtures/reducer_housing/drawing-spec.json").read_bytes())
    raw["validation"]["readiness"] = "incomplete"
    params = raw["geometry"]["parameters"]
    params["feature_expectations"] = [{"kind": "circle_hole", "center_mm": [56, 58], "diameter_mm": 36}]
    write(path, raw)
    first = generate(sandbox, path)
    blocked(first, "READINESS_INCOMPLETE")
    raw["validation"]["readiness"] = "fit_ready"
    required = params.pop("feature_expectations")
    write(path, raw)
    blocked(generate(sandbox, path, validate=True), "REQUIREMENTS_WEAKENED")
    retry = generate(sandbox, path)
    blocked(retry, "REQUIREMENTS_WEAKENED")
    assert first["task_id"] != retry["task_id"]
    # A different source directory is entitled to its own design.
    other = path.parent.parent / "another" / path.name
    other.parent.mkdir()
    write(other, raw)
    assert generate(sandbox, other, validate=True)["status"] == "valid"
    params["feature_expectations"] = required
    write(path, raw)
    before = {f.name: digest(f) for f in path.parent.iterdir() if f.is_file()}
    target = drawing(generate(sandbox, path))
    review = review_drawing(target)
    assert review["origin"] == "controlled_pipeline" and review["status"] == "passed"
    assert {f.name: digest(f) for f in path.parent.iterdir() if f.is_file()} == before


def test_broken_implicit_map_cannot_be_forgotten_with_a_new_task(project):
    path, sandbox = project
    mapping = path.parent / "reference-map.json"
    write(mapping, {"schema": "cad-reference-map/v1"})
    readonly = MCPWorkspaceSandbox(sandbox.workspace_root, allowed_read_roots=[path.parent], read_only=True)
    blocked(generate(readonly, path, validate=True), "REFERENCE_INCOMPLETE")
    assert not (Path.home() / ".cad-operations" / "evidence").exists()
    assert not list(sandbox.tasks_root.iterdir())
    blocked(generate(sandbox, path), "REFERENCE_INCOMPLETE")
    mapping.unlink()
    blocked(generate(sandbox, path), "REQUIREMENTS_WEAKENED")
    assert not list(sandbox.tasks_root.rglob("drawing.dxf"))


def reference(sample, font):
    return {
        "schema": "cad-reference-map/v1", "units": "mm",
        "current_sha256": digest(sample), "reference_sha256": digest(sample), "parameters": [],
        "regions": [{"id": "main", "current_bounds": [30, 30, 205, 205],
                     "reference_bounds": [30, 30, 205, 205], "mode": "depiction"}],
        "font_maps": {role: {style: str(font) for style in ("Standard", "normal", "title", "DIM")}
                      for role in ("current", "reference")},
    }


@pytest.mark.parametrize("escape", ["mapping", "font", "hardlink"])
def test_reference_cannot_read_unapproved_siblings(project, tmp_path, monkeypatch, escape):
    path, sandbox = project
    unapproved = tmp_path / "private"
    unapproved.mkdir()
    outside = unapproved / "private.json"
    outside.write_text("PRIVATE", encoding="utf-8")
    mapping = path.parent / "reference-map.json"
    if escape == "mapping":
        raw = json.loads(path.read_bytes())
        raw["geometry"]["parameters"] = {"reference_comparison": {
            "mapping": os.path.relpath(outside, path.parent), "reference": "reference.dxf"}}
        write(path, raw)
    elif escape == "font":
        sample = path.parent / "reference.dxf"
        import ezdxf
        ezdxf.new("R2010").saveas(sample)
        write(mapping, reference(sample, unapproved / "private.ttf"))
    else:
        try:
            os.link(outside, mapping)
        except OSError as error:
            pytest.skip(f"hard links unavailable: {error}")
    original_open = Path.open

    def guarded(file, *args, **kwargs):
        assert not file.is_relative_to(unapproved)
        assert not (escape == "hardlink" and file == mapping)
        return original_open(file, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)
    blocked(generate(sandbox, path), "REFERENCE_INCOMPLETE")


def test_mcp_replays_original_mapping_and_approval_with_only_task_local_fonts(project, monkeypatch):
    path, sandbox = project
    # The sample is intentionally byte-identical to a subsequent generation.
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1770000000")
    original = drawing(generate(sandbox, path))
    sample = path.parent / "reference.dxf"
    shutil.copyfile(original, sample)
    font = path.parent / "DejaVuSans.ttf"
    shutil.copyfile(Path(get_data_path()) / "fonts" / "ttf" / font.name, font)
    mapping = path.parent / "reference-map.json"
    write(mapping, reference(sample, font))
    pending = drawing(generate(sandbox, path))
    review = review_drawing(pending)
    assert review["reference"]["status"] == "needs_visual_review"
    assert review["status"] == "pending_confirmation" and not review["delivery_allowed"]
    assert "SOURCE_BASELINE_CHANGED" in {i["code"] for i in review_drawing(original)["issues"]}
    detached = path.parent.parent / "copy.json"
    shutil.copyfile(path, detached)
    other = review_drawing(pending, spec_path=detached)
    assert "REFERENCE_INCOMPLETE" in {i["code"] for i in other["issues"]}
    raw = json.loads(path.read_bytes())
    raw["geometry"]["parameters"] = {"reference_comparison": {
        "mapping": mapping.name, "reference": sample.name, "approval": "approval.json"}}
    write(path, raw)
    write(path.parent / "approval.json", {
        "status": "approved", "reviewer": "QA", "current_sha256": digest(original),
        "reference_sha256": digest(sample), "mapping_sha256": digest(mapping),
    })
    released = drawing(generate(sandbox, path))
    # Simulate moving the source off-line. Approval verification must only
    # open authenticated copies and must keep the original map digest.
    font.rename(font.with_suffix(".archived"))
    verified = review_drawing(released)
    assert verified["status"] == "passed", verified["issues"]
    assert verified["reference"]["visual_review"] == "approved"
    assert verified["bindings"]["reference_mapping"]["sha256"] == digest(mapping)
    staged = Path(verified["bindings"]["reference_font_current_0"]["path"])
    assert staged.is_relative_to(sandbox.tasks_root)
    staged.write_bytes(b"changed")
    assert not review_drawing(released)["delivery_allowed"]
