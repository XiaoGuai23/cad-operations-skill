"""The generation and delivery entry points enforce their contracts without a desktop CAD."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from cad_skill_core import cli, pipeline
from cad_skill_core.inspection import unified_acceptance
from cad_skill_core.inspection.workflow import review_drawing
from cad_skill_core.mcp.http_app import create_mcp_http_app
from cad_skill_core.mcp.registry import _acceptance_artifacts, call_mcp_tool
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox
from tests.helpers import copy_example


def forbidden(*args, **kwargs):
    pytest.fail("Blocked operation was invoked")


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "profile"
    home.mkdir()
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(pipeline, "execute_autocad", forbidden)


@pytest.fixture
def task(tmp_path):
    return copy_example("simple-flange", tmp_path)


def update_spec(task, **fields):
    path = task / "work" / "drawing-spec.json"
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    raw.setdefault("validation", {}).update(fields)
    path.write_text(json.dumps(raw), encoding="utf-8")
    return path, raw


@pytest.mark.parametrize("state", ["blocked", "failed", "incomplete", "pending_confirmation"])
def test_unready_spec_without_missing_list_blocks_every_entry(task, monkeypatch, capsys, state):
    path, raw = update_spec(task, readiness=state, missing=[], conflicts=[])
    monkeypatch.setattr(pipeline, "run_repair_loop", forbidden)
    assert cli.main(["validate-spec", str(path), "--json"]) == 1
    validation = json.loads(capsys.readouterr().out)
    assert validation["readiness"] == state and not validation["preflight"]["draft_allowed"]
    result = pipeline.run_task(task, pipeline.PipelineOptions(run_autocad=True))
    assert result.status == "failed" and result.dxf_path is None
    data = json.loads(result.audit_path.read_bytes())
    assert not data["delivery_allowed"] and data["preflight"]["readiness"] == state
    assert [item["operation"] for item in data["pipeline_calls"]] == [
        "load_spec", "preflight", "validate_reconstruction", "validate_comparison",
        "prior_job_requirements",
    ]
    assert not any(p.suffix in {".dwg", ".dxf", ".pdf"} for p in result.outputs)
    sandbox = MCPWorkspaceSandbox(task)
    for tool in ("cad_validate_spec", "cad_generate_mechanical_2d"):
        for arg in ({"spec": raw}, {"spec_path": str(path)}):
            reply = call_mcp_tool(sandbox, tool, arg)
            assert reply["isError"] and reply["structuredContent"]["status"] == "blocked_by_spec_validation"
            assert not reply["structuredContent"]["delivery_allowed"]


def test_pending_mating_dims_are_not_promoted_by_label_or_preview(task):
    update_spec(task, readiness="fit_ready", unconfirmed_mating_params=["bearing_seat"])
    blocked = pipeline.run_task(task, pipeline.PipelineOptions(run_autocad=True))
    assert blocked.status == "failed"
    update_spec(task, readiness="schematic_only")
    draft = pipeline.run_task(task, pipeline.PipelineOptions(run_autocad=True))
    audit = json.loads(draft.audit_path.read_bytes())
    assert draft.status == "partial" and Path(draft.dxf_path).is_file()
    assert audit["autocad"]["status"] == "not-run" and not audit["delivery_allowed"]
    assert audit["preflight"]["status"] == "pending_confirmation"
    assert not any(p.suffix in {".dwg", ".pdf"} for p in draft.outputs)


def test_real_trace_and_bound_source_survive_reopen_but_not_an_external_copy(task):
    result = pipeline.run_task(task)
    data = json.loads(result.audit_path.read_bytes())
    assert data["artifact_role"] == "working_copy" and not data["delivery_allowed"]
    trace = [item["operation"] for item in data["pipeline_calls"]]
    assert trace[:6] == [
        "load_spec", "preflight", "validate_reconstruction", "validate_comparison",
        "prior_job_requirements", "run_repair_loop",
    ]
    for operation in ("write_dxf", "plan_layout", "apply_annotations", "inspect_drawing",
                      "render_preview", "review_reference", "review_gears",
                      "audit_mechanical_dfm", "review_drawing"):
        assert operation in trace
    assert "execute_autocad" not in trace
    assert data["workflow"]["origin"] == "controlled_pipeline"
    final = Path(result.dxf_path)
    assert review_drawing(final, formal=False)["origin"] == "controlled_pipeline"
    copy = task / "copy.dxf"
    copy.write_bytes(final.read_bytes())
    copied = review_drawing(copy, formal=False, audit=data)
    assert copied["origin"] == "external" and not copied["delivery_allowed"]


def test_dfm_failure_blocks_native_even_when_visual_review_passes(task, monkeypatch):
    monkeypatch.setattr(pipeline, "audit_mechanical_dfm", lambda **k: {
        "status": "failed", "issue_count": 1,
        "issues": [{"code": "TOO_THIN", "severity": "error", "message_zh": "壁厚不足"}],
    })
    result = pipeline.run_task(task, pipeline.PipelineOptions(run_autocad=True))
    data = json.loads(result.audit_path.read_bytes())
    assert result.status == "partial" and not data["delivery_allowed"]
    assert data["autocad"]["status"] == "not-run"
    assert any(i["code"] == "TOO_THIN" and i["severity"] == "error" for i in data["issues"])
    assert not any(p.suffix in {".dwg", ".pdf"} for p in result.outputs)


def test_mutated_generation_cannot_remove_required_views_or_reuse_previous_output(task, monkeypatch):
    real = pipeline.run_repair_loop

    def drop_view(*args, **kwargs):
        result = real(*args, **kwargs)
        result.spec.requirements.views.clear()
        return result

    old = pipeline.run_task(task)
    assert cli._acceptance_directory_target(task) == Path(old.dxf_path)
    monkeypatch.setattr(pipeline, "run_repair_loop", drop_view)
    failed = pipeline.run_task(task, pipeline.PipelineOptions(run_autocad=True))
    assert failed.status == "failed" and failed.dxf_path is None and Path(old.dxf_path).is_file()
    assert "immutable engineering payload" in failed.audit_path.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="旧版本"):
        cli._acceptance_directory_target(task)


def test_explicit_spec_does_not_replace_conflicting_work_file(task, monkeypatch):
    current = task / "work" / "drawing-spec.json"
    original = current.read_bytes()
    other = task / "another.json"
    raw = json.loads(original)
    raw["project"]["name"] = "another project"
    other.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setattr(pipeline, "run_repair_loop", forbidden)
    result = pipeline.run_task(other, task)
    assert result.status == "failed" and current.read_bytes() == original
    assert "INPUT_SPEC_CONFLICT" in result.audit_path.read_text(encoding="utf-8")


def test_competing_replacement_after_actual_publication_backend(task, monkeypatch):
    # Windows restricted volumes take a handle-based rename instead of linking.
    # Exercise either actual backend, then race the identity check.
    paths = pipeline.prepare_task(task)
    source = paths.work / "checked.md"
    source.write_text("checked", encoding="utf-8")
    artifact = pipeline._snapshot_artifact(source, "markdown", "drawing.md")
    publish = pipeline._publish_staged_file

    def compete(temporary, published):
        leftover = publish(temporary, published)
        other = paths.output / "competing.md"
        other.write_text("independent", encoding="utf-8")
        other.replace(published.path)
        return leftover

    monkeypatch.setattr(pipeline, "_publish_staged_file", compete)
    with pytest.raises(pipeline.PipelineInputError, match="identity changed"):
        pipeline._publish_transaction(paths, (artifact,), {"drawing.md": "drawing.md", "manifest.json": "manifest.json"})
    assert (paths.output / "drawing.md").read_text(encoding="utf-8") == "independent"
    assert not (paths.output / "manifest.json").exists()


@pytest.mark.parametrize("status", ["pending_confirmation", "failed", "blocked", "passed"])
def test_allow_pending_never_authorizes_delivery_without_positive_decision(task, capsys, monkeypatch, status):
    target = task / "input.dxf"
    target.write_bytes(b"test")
    monkeypatch.setattr(unified_acceptance, "run_unified_acceptance", lambda *a, **kw: {
        "tier": "delivery", "status": status, "delivery_allowed": False,
    })
    rc = cli.main(["acceptance", str(target), "--tier", "delivery", "--no-native", "--allow-pending", "--json"])
    assert rc == 1 and not json.loads(capsys.readouterr().out)["delivery_allowed"]


@pytest.mark.parametrize("style_fault", [None, "missing", "readback_failed"])
def test_only_bound_approved_bytes_are_downloadable(tmp_path, monkeypatch, style_fault):
    import ezdxf
    from cad_skill_core.cad_drivers import delivery_evidence
    from cad_skill_core.inspection import _delivery_release
    from cad_skill_core.inspection.engineering_style import inspect_engineering_style

    workspace = tmp_path / "web"
    sandbox = MCPWorkspaceSandbox(workspace)
    task_id, root = sandbox.allocate_task_dir("accept")
    target = workspace / "part.dxf"
    doc = ezdxf.new("R2018")
    doc.units = 4
    doc.modelspace().add_lwpolyline([(0, 0), (20, 0), (20, 20), (0, 20)], close=True)
    doc.modelspace().add_circle((10, 10), 2)
    doc.saveas(target)
    out = root / "unified-acceptance.json"

    def binding(path):
        return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}

    # Keep the real workflow, approval, publication and download checks. Only
    # the private converter's DWG/PDF bytes and their readback are simulated.
    def convert(source, *, output_dir, evidence_filename, **kwargs):
        dwg, pdf = output_dir / "part.dwg", output_dir / "part.pdf"
        dwg.write_bytes(b"AC1032" + bytes(128))
        pdf.write_bytes(b"%PDF-1.7\n%%EOF\n")
        simulated_readback = output_dir / "part-readback.dxf"
        simulated_readback.write_bytes(source.read_bytes())
        styles = {"source": inspect_engineering_style(ezdxf.readfile(source)),
                  "readback": inspect_engineering_style(ezdxf.readfile(simulated_readback))}
        if style_fault == "readback_failed":
            styles["readback"]["status"] = "failed"
        checks = {name: {"id": name, "status": "passed", "missing_evidence": []}
                  for name in delivery_evidence.ALL_FORMAL_DELIVERY_CHECKS}
        checks["dwg_reopen_audit"]["readback_dxf_sha256"] = binding(simulated_readback)["sha256"]
        data = {
            "status": "passed", "source_dxf_sha256": binding(source)["sha256"],
            "driver": {"product_name": "test"}, "missing_evidence": [], "checks": checks,
            "verification_backend": "opensource_vector_closed_loop", "plot_layouts": ["Model"],
            "bound_files": {"source_dxf": binding(source), "delivered_dwg": binding(dwg),
                            "delivered_pdf": {**binding(pdf), "page_count": 1}},
        }
        if style_fault != "missing":
            data["engineering_style"] = styles
        receipt = output_dir / evidence_filename
        receipt.write_text(json.dumps(data), encoding="utf-8")
        return {**data, "evidence_path": str(receipt)}

    fresh = {"fresh": True, "status": "passed", "mismatches": []}

    def check_receipt(receipt, *, require_local_receipt, **kwargs):
        assert require_local_receipt is True
        assert receipt["artifact_role"] == "formal_delivery"
        return fresh

    monkeypatch.setattr(unified_acceptance, "run_formal_delivery_verification", convert)
    monkeypatch.setattr(_delivery_release, "verify_delivery_evidence_freshness", lambda *a, **k: fresh)
    monkeypatch.setattr(delivery_evidence, "verify_delivery_evidence_freshness", check_receipt)
    report = unified_acceptance.run_unified_acceptance(
        target, tier="delivery", driver_preference="opensource", run_native_delivery=True,
        output_report_path=out,
    )
    if style_fault:
        assert report["status"] == "failed" and not report["delivery_allowed"]
        assert report["checks_by_id"]["formal_dwg_pdf_delivery"]["evidence"]["failed_stage"] == "engineering_style"
        assert not (root / "part.dwg").exists() and not (root / "part.pdf").exists()
        return
    assert report["status"] == "passed", report["checks_by_id"]["formal_dwg_pdf_delivery"]

    def publish():
        out.write_text(json.dumps(report), encoding="utf-8")
        sandbox.write_task_metadata(task_id, {"domain": "acceptance", "artifacts": _acceptance_artifacts(report, out), **report})

    url = f"/api/v1/tasks/{task_id}/artifacts/part.dwg"
    with TestClient(create_mcp_http_app(workspace)) as client:
        for status in ["failed", "blocked", "pending_confirmation", "incomplete"]:
            report["status"] = status
            publish()
            assert not any(a["name"] == "part.dwg" for a in sandbox.read_task_metadata(task_id)["artifacts"])
            assert client.get(url).status_code == 403
        report["status"] = "passed"
        publish()
        response = client.get(url)
        assert response.status_code == 200 and response.headers["X-CAD-Delivery-Allowed"] == "true"
        pdf_url = url.removesuffix("dwg") + "pdf"
        assert client.get(pdf_url).status_code == 200
        fresh["status"] = "pending_confirmation"
        assert client.get(url).status_code == 403
        fresh["status"] = "passed"
        fresh["fresh"] = False
        assert client.get(url).status_code == 403
        fresh["fresh"] = True
        sidecar = target.with_name("drawing-spec.json")
        sidecar.write_text('{"validation":{"readiness":"incomplete"}}', encoding="utf-8")
        assert client.get(url).status_code == client.get(pdf_url).status_code == 403
        sidecar.write_text('{"validation":{"readiness":"fit_ready"}}', encoding="utf-8")
        assert client.get(url).status_code == 403  # The input set changed.
        sidecar.unlink()
        assert client.get(url).status_code == 200
        outside = tmp_path / "outside.json"
        outside.write_text("{}", encoding="utf-8")
        real_resolve = MCPWorkspaceSandbox.resolve_readable_file

        def reject_external(self, path):
            assert Path(path) != outside, "a report must not authorize a new filesystem root"
            return real_resolve(self, path)

        monkeypatch.setattr(MCPWorkspaceSandbox, "resolve_readable_file", reject_external)
        report["workflow"]["bindings"]["untrusted"] = binding(outside)
        publish()
        assert client.get(url).status_code == 403
        report["workflow"]["bindings"].pop("untrusted")
        receipt = report.pop("local_acceptance_receipt")
        publish()
        assert client.get(url).status_code == 403
        report["local_acceptance_receipt"] = receipt
        publish()
        assert client.get(url).status_code == 200
        out.write_bytes(out.read_bytes() + b"\n")
        assert client.get(url).status_code == 403
        publish()
        target.write_bytes(target.read_bytes() + b"\n")
        assert client.get(url).status_code == 403
