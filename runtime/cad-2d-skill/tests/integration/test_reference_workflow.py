"""A paper trace is a draft, even when renamed or submitted to acceptance."""
import hashlib
import json
from pathlib import Path
import shutil

import ezdxf
import pytest
from reportlab.pdfgen.canvas import Canvas

from cad_skill_core.cli import main
from cad_skill_core.inspection.workflow import review_drawing
from cad_skill_core.mechanical_trace import reconstruct
from cad_skill_core.pipeline import run_task

FIXTURE = Path(__file__).parents[1] / "fixtures/reducer_housing/drawing-spec.json"


def sample(path):
    pdf = Canvas(str(path), pagesize=(400, 300))
    pdf.rect(10, 10, 380, 280)
    pdf.circle(100, 130, 50)
    pdf.circle(215, 130, 30)
    pdf.save()
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def setup(root):
    files = root / "input"
    files.mkdir()
    source = files / "箱体 原图.pdf"
    ref = dict(source=source.name, sha256=sample(source), location="page 1",
               visual_review="reviewed", views=["front", "top", "left"],
               minimum_dimensions=9, section_labels=[], unresolved=[])
    spec = json.loads(FIXTURE.read_text(encoding="utf-8"))
    spec["geometry"]["parameters"]["reference_redraw"] = True
    write(files / "drawing-spec.json", spec)
    write(files / "reconstruction.json", ref)
    return files, spec, ref


def test_detached_trace_cannot_be_approved(tmp_path):
    from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance
    src = tmp_path / "原件.pdf"
    sample(src)
    dst = tmp_path / "草稿"
    result = reconstruct(src, 1, dst)
    target = tmp_path / "renamed.dxf"
    shutil.copyfile(dst / "draft.dxf", target)
    review = review_drawing(target)
    assert not review["delivery_allowed"], review
    assert "REFERENCE_TRACE_DRAFT" in {i["code"] for i in review["issues"]}
    assert result["draft_sha256"] == hashlib.sha256(target.read_bytes()).hexdigest()
    assert result["delivery_allowed"] is False and result["native_dimensions"] == 0
    assert result["units"] == "paper mm" and result["origin"] == "reference_trace"
    doc = ezdxf.readfile(target)
    doc.saveas(tmp_path / "resaved.dxf")
    assert not review_drawing(tmp_path / "resaved.dxf")["delivery_allowed"]
    full = run_unified_acceptance(target, tier="delivery", run_native_delivery=False,
                                  delivery_output_dir=tmp_path / "deliver")
    assert full["status"] == "failed" and not full["delivery_allowed"]
    assert not any((tmp_path / "deliver").glob("*.dwg"))
    # A 2.17.4 trace had no registered app marker. It still carries the
    # reserved three-layer palette and linetype.
    from cad_skill_core.reference_review import TRACE_APPID
    doc.modelspace()[0].discard_xdata(TRACE_APPID)
    doc.appids.remove(TRACE_APPID)
    doc.modelspace().add_text("FOR REVIEW", dxfattribs={"layer": "0"})
    doc.saveas(tmp_path / "legacy.dxf")
    assert not review_drawing(tmp_path / "legacy.dxf")["delivery_allowed"]


def test_integrated_trace_cli(tmp_path, capsys):
    src = tmp_path / "原件.pdf"
    sample(src)
    dest = tmp_path / "page 1"
    args = ["trace-reference", str(src), "1", str(dest), "--json"]
    assert main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report == json.loads((dest / "review.json").read_text(encoding="utf-8"))
    assert report["status"] == "needs_visual_review" and report["entities"]["CIRCLE"] == 2
    original = (dest / "draft.dxf").read_bytes()
    assert main(args) != 0
    assert (dest / "draft.dxf").read_bytes() == original
    capsys.readouterr()
    args[2:4] = ["8", str(tmp_path / "missing")]
    assert main(args) != 0
    error = json.loads(capsys.readouterr().out)
    assert error["status"] == "failed" and not error["delivery_allowed"]
    assert not (tmp_path / "missing/draft.dxf").exists()


@pytest.mark.parametrize("change", ["delete", "wrong_page", "invalid_pdf", "pending", "unresolved", "duplicate"])
def test_validate_spec_blocks_false_clearance(tmp_path, capsys, change):
    files, _, ref = setup(tmp_path)
    checklist = files / "reconstruction.json"
    if change == "wrong_page":
        ref["location"] = "page 2"
    if change == "invalid_pdf":
        data = b"not a document"
        (files / ref["source"]).write_bytes(data)
        ref["sha256"] = hashlib.sha256(data).hexdigest()
    if change == "pending":
        ref["visual_review"] = "pending"
    if change == "unresolved":
        ref["unresolved"] = ["B-B section not legible"]
    write(checklist, ref)
    if change == "duplicate":
        checklist.write_text('{"minimum_dimensions":42,' + json.dumps(ref)[1:], encoding="utf-8")
    if change == "delete":
        checklist.unlink()
    assert main(["validate-spec", str(files / "drawing-spec.json"), "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert not payload["delivery_allowed"] and payload["status"] == "blocked_by_spec_validation"


def test_failed_attempt_pins_reference_requirements(tmp_path):
    files, spec, ref = setup(tmp_path)
    spec["validation"]["readiness"] = "incomplete"
    write(files / "drawing-spec.json", spec)
    assert run_task(tmp_path).status == "failed"
    spec["validation"]["readiness"] = "fit_ready"
    write(files / "drawing-spec.json", spec)
    ref["minimum_dimensions"] = 1
    write(files / "reconstruction.json", ref)
    second = run_task(tmp_path)
    assert second.status == "failed" and "REQUIREMENTS_WEAKENED" in second.audit_path.read_text(encoding="utf-8")
    del spec["geometry"]["parameters"]["reference_redraw"]
    write(files / "drawing-spec.json", spec)
    (files / "reconstruction.json").unlink()
    assert run_task(tmp_path).status == "failed"


def test_review_rechecks_real_source_and_native_dimensions(tmp_path):
    files, spec, ref = setup(tmp_path)
    result = run_task(tmp_path)
    assert result.status == "partial", result.audit_path.read_text(encoding="utf-8")[:1600]
    original = Path(result.dxf_path)
    review = review_drawing(original)
    assert review["status"] == "passed", review["issues"]
    assert review["reference"]["reconstruction"]["status"] == "passed"
    assert review["bindings"]["redraw_source"]["sha256"] == ref["sha256"]
    detached = tmp_path / "imported.dxf"
    shutil.copyfile(original, detached)
    ref["minimum_dimensions"] = 10
    write(files / "reconstruction.json", ref)
    report = review_drawing(detached, spec_path=files / "drawing-spec.json")
    assert not report["delivery_allowed"]
    assert any("DIMENSION" in i["message"] for i in report["issues"])
    (files / "reconstruction.json").unlink()
    assert not review_drawing(detached, spec_path=files / "drawing-spec.json")["delivery_allowed"]
    assert not review_drawing(original)["delivery_allowed"]


def test_mcp_redraw_copies_original_and_never_weakens_scope_on_new_job(tmp_path):
    from cad_skill_core.mcp.registry import call_mcp_tool
    from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox

    files, spec, ref = setup(tmp_path)
    source = files / "drawing-spec.json"
    sandbox = MCPWorkspaceSandbox(tmp_path / "studio", allowed_read_roots=[files])

    def request():
        reply = call_mcp_tool(sandbox, "cad_generate_mechanical_2d", {"spec_path": str(source)})
        return reply["structuredContent"]

    ref["visual_review"] = "pending"
    write(files / "reconstruction.json", ref)
    failed = request()
    assert not failed["delivery_allowed"] and failed["status"] == "blocked_by_spec_validation"
    ref["visual_review"] = "reviewed"
    write(files / "reconstruction.json", ref)
    generated = request()
    assert generated["status"] == "partial", generated.get("error")
    path = next(Path(a["path"]) for a in generated["artifacts"] if a["name"] == "drawing.dxf")
    assert (path.parent.parent / "input" / ref["source"]).read_bytes() == (files / ref["source"]).read_bytes()
    assert review_drawing(path)["status"] == "passed"
    ref["minimum_dimensions"] = 0
    write(files / "reconstruction.json", ref)
    retry = request()
    assert retry["status"] == "blocked_by_spec_validation"
    assert "REQUIREMENTS_WEAKENED" in {i["code"] for i in retry["preflight"]["issues"]}


def test_detached_drawing_keeps_an_implicit_original_checklist(tmp_path):
    files, spec, ref = setup(tmp_path)
    del spec["geometry"]["parameters"]["reference_redraw"]
    spec_file = files / "drawing-spec.json"
    write(spec_file, spec)
    result = run_task(tmp_path)
    assert result.status == "partial"
    target = tmp_path / "copy.dxf"
    shutil.copyfile(result.dxf_path, target)
    assert review_drawing(target, spec_path=spec_file)["status"] == "passed"
    for minimum in (8, 0):
        ref["minimum_dimensions"] = minimum
        write(files / "reconstruction.json", ref)
        assert not review_drawing(target, spec_path=spec_file)["delivery_allowed"]
    (files / "reconstruction.json").unlink()
    assert not review_drawing(target, spec_path=spec_file)["delivery_allowed"]


def test_early_missing_source_does_not_allow_reducing_minimum(tmp_path):
    files, spec, ref = setup(tmp_path)
    source = files / ref["source"]
    data = source.read_bytes()
    source.unlink()
    assert run_task(tmp_path).status == "failed"
    source.write_bytes(data)
    ref["minimum_dimensions"] -= 1
    write(files / "reconstruction.json", ref)
    result = run_task(tmp_path)
    assert result.status == "failed"
    assert "REQUIREMENTS_WEAKENED" in result.audit_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("pending", [True, False])
def test_explicit_source_keeps_neighboring_reference_inputs(tmp_path, pending):
    files, spec, ref = setup(tmp_path)
    del spec["geometry"]["parameters"]["reference_redraw"]
    write(files / "drawing-spec.json", spec)
    if pending:
        ref["visual_review"] = "pending"
        write(files / "reconstruction.json", ref)
    output = tmp_path / "another-job"
    job = run_task(files / "drawing-spec.json", output)
    if pending:
        assert job.status == "failed" and not job.dxf_path
        assert "REFERENCE_INCOMPLETE" in job.audit_path.read_text(encoding="utf-8")
    else:
        assert job.status == "partial"
        for name in (ref["source"], "reconstruction.json"):
            assert (output / "input" / name).read_bytes() == (files / name).read_bytes()
        assert review_drawing(Path(job.dxf_path))["reference"]["reconstruction"]["status"] == "passed"
        # A different document in the same destination must survive the retry.
        saved = output / "input" / ref["source"]
        saved.write_bytes(b"local revision")
        assert run_task(files / "drawing-spec.json", output).status == "failed"
        assert saved.read_bytes() == b"local revision"


def test_work_folder_checklist_is_reviewed_in_place(tmp_path):
    files, _, _ = setup(tmp_path)
    work = tmp_path / "work"
    files.rename(work)
    result = run_task(tmp_path)
    assert result.status == "partial"
    assert not (files / "reconstruction.json").exists()
    assert review_drawing(result.dxf_path)["reference"]["reconstruction"]["status"] == "passed"
    assert run_task(tmp_path).status == "partial"


@pytest.mark.parametrize("location", ["input", "work", "detached"])
def test_implicit_map_is_mandatory_even_on_early_failure_and_retry(tmp_path, location, capsys):
    spec = json.loads(FIXTURE.read_text(encoding="utf-8"))
    inputs = tmp_path / "input"
    inputs.mkdir()
    folder = tmp_path / "work" if location == "work" else inputs
    folder.mkdir(exist_ok=True)
    spec_path = folder / "drawing-spec.json"
    write(spec_path, spec)
    mapping = inputs / "reference-map.json"
    write(mapping, {"schema": "cad-reference-map/v1"})
    assert main(["validate-spec", str(spec_path), "--json"]) != 0
    assert "REFERENCE_INCOMPLETE" in capsys.readouterr().out
    job = tmp_path / "other-job" if location == "detached" else tmp_path
    first = run_task(spec_path, job) if location == "detached" else run_task(job)
    assert first.status == "failed" and not first.dxf_path
    assert "REFERENCE_INCOMPLETE" in first.audit_path.read_text("utf-8")
    mapping.unlink()
    retry = run_task(job)
    assert retry.status == "failed" and not retry.dxf_path
    assert "REQUIREMENTS_WEAKENED" in retry.audit_path.read_text("utf-8")


def test_mcp_inline_or_work_folder_cannot_forget_redraw_inputs(tmp_path):
    from cad_skill_core.mcp.registry import call_mcp_tool
    from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox

    files, spec, ref = setup(tmp_path)
    sandbox = MCPWorkspaceSandbox(tmp_path / "studio", allowed_read_roots=[tmp_path])
    work = tmp_path / "work"
    work.mkdir()
    ref["visual_review"] = "pending"
    write(files / "reconstruction.json", ref)
    spec_file = work / "drawing-spec.json"
    for inputs in [{"spec": spec}, {"spec_path": str(spec_file)}]:
        if "spec_path" in inputs:
            del spec["geometry"]["parameters"]["reference_redraw"]
            write(spec_file, spec)
        for tool in ("cad_validate_spec", "cad_generate_mechanical_2d"):
            result = call_mcp_tool(sandbox, tool, inputs)["structuredContent"]
            assert result["status"] == "blocked_by_spec_validation", result.get("error")
            assert any(i["code"] == "REFERENCE_INCOMPLETE" for i in result["preflight"]["issues"])
            assert result["delivery_allowed"] is False and not result.get("artifacts")
