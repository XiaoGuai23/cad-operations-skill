"""A projection must never turn the previous drawing into its scratch space."""

import json
from pathlib import Path
from types import SimpleNamespace

import ezdxf
import pytest

from cad_skill_core import pipeline
from cad_skill_core.modeling3d import step_hlr
from cad_skill_core.modeling3d.exporters import export_3d_dxf
from cad_skill_core.modeling3d.hlr_projector import project_external_3d_file_to_2d
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D


@pytest.fixture
def box():
    return build_solid_mesh(Box3D(kind="box", width=60, depth=40, height=20, source_id="src"))


def test_projection_review_requires_the_exact_source_run(box, tmp_path):
    from cad_skill_core.inspection.workflow import review_drawing

    src = export_3d_dxf(box, tmp_path / "box.dxf")
    result = project_external_3d_file_to_2d(src, tmp_path / "model")
    sheet = Path(result["dxf_path"])
    task = Path(result["task_dir"])
    master = task / "output" / "drawing.dxf"
    review = review_drawing(sheet)
    assert review["origin"] == "controlled_pipeline"
    assert review["status"] == "passed", review["issues"]
    assert Path(review["bindings"]["projection_master"]["path"]) == master
    assert Path(review["bindings"]["drawing_spec"]["path"]) == task / "work" / "drawing-spec.json"

    copy = tmp_path / "copy.dxf"
    copy.write_bytes(sheet.read_bytes())
    detached = review_drawing(copy)
    assert detached["origin"] == "external"
    assert not detached["delivery_allowed"]

    original = master.read_bytes()
    for path in (master, sheet):
        doc = ezdxf.readfile(path)
        doc.modelspace().add_line((10, 20), (30, 40))
        doc.saveas(path)
        changed = review_drawing(sheet)
        assert changed["origin"] == "external"
        assert not changed["delivery_allowed"]
        path.write_bytes(original)
    (task / "work" / "drawing-spec.json").write_bytes(b"{}")
    assert not review_drawing(sheet)["delivery_allowed"]


def test_repeat_projection_retains_first_drawings_and_audit(box, tmp_path):
    src = export_3d_dxf(box, tmp_path / "box.dxf")
    out = tmp_path / "result"
    first = project_external_3d_file_to_2d(src, out)
    assert first["status"] == "passed"
    assert Path(first["dxf_path"]) == out / "projected_2d.dxf"
    before = {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}
    second = project_external_3d_file_to_2d(src, out, scale="1:2")
    assert second["status"] == "passed"
    assert all(p.read_bytes() == payload for p, payload in before.items())
    assert Path(second["dxf_path"]).parent != out
    assert Path(second["audit_path"]).is_file()
    assert Path(second["audit_path"]).parent.parent == Path(second["task_dir"])
    audit = json.loads(Path(second["audit_path"]).read_text(encoding="utf-8"))
    assert all((Path(second["task_dir"]) / item["path"]).is_file() for item in audit["artifacts"])
    for ext in ("dxf", "png", "svg"):
        assert Path(second[f"{ext}_path"]).is_file()


def test_failed_retry_does_not_delete_same_named_input_or_previous_results(box, tmp_path, monkeypatch):
    src = export_3d_dxf(box, tmp_path / "projected_2d.dxf")
    first = {src: src.read_bytes()}
    for name in ("projected_2d.png", "projected_2d.svg", "hlr_task/output/drawing.dxf", "hlr_task/work/drawing-spec.json"):
        other = tmp_path / name
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_bytes(b"preserve")
        first[other] = b"preserve"

    def fail(task_dir, options):
        audit = task_dir / "output" / "audit.json"
        audit.parent.mkdir(exist_ok=True)
        audit.write_bytes(b"{}")
        return pipeline.PipelineResult("failed", task_dir, (audit,), audit)

    monkeypatch.setattr(pipeline, "run_task", fail)
    result = project_external_3d_file_to_2d(src, tmp_path)
    assert result["status"] == "failed"
    assert all(p.is_file() and p.read_bytes() == payload for p, payload in first.items())
    assert all(result[k] is None for k in ("dxf_path", "svg_path", "png_path"))


@pytest.mark.parametrize("analytic", [False, True])
def test_step_does_not_overwrite_existing_output(box, tmp_path, monkeypatch, analytic):
    src = tmp_path / "box.step"
    src.write_bytes(b"original")
    out = tmp_path / "views.dxf"
    out.write_bytes(b"user drawing")
    if analytic:
        monkeypatch.setattr(step_hlr, "_is_analytic_hlr_ocp_available", lambda: False)
        result = step_hlr.project_step_analytic_views(box, output_dxf_path=out)
        dest = Path(result["output_dxf_path"])
    else:
        def view(doc, *_):
            line = doc.modelspace().add_line((0, 0), (10, 10))
            return [line], {"visible": 1, "hidden": 0}

        monkeypatch.setattr(step_hlr, "_read_projection_step", lambda _: (object(), False))
        monkeypatch.setattr(step_hlr, "_draw_view", view)
        dest = Path(step_hlr.project_step(src, out)["output"])
    assert out.read_bytes() == b"user drawing" and src.read_bytes() == b"original"
    assert dest != out and not ezdxf.readfile(dest).audit().has_errors


@pytest.mark.parametrize("analytic", [True, False])
def test_reparse_parent_rejected_before_creating_directories(tmp_path, monkeypatch, box, analytic):
    # Simulate a Windows junction even where creating real links is not permitted.
    parent = tmp_path / "junction"
    parent.mkdir()
    src = export_3d_dxf(box, tmp_path / "model.dxf")
    lstat = Path.lstat

    def junction(path):
        info = lstat(path)
        if path == parent:
            return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400)
        return info

    monkeypatch.setattr(Path, "lstat", junction)
    monkeypatch.setattr(step_hlr, "_is_analytic_hlr_ocp_available", lambda: False)
    with pytest.raises(ValueError, match="symlink|reparse"):
        if analytic:
            step_hlr.project_step_analytic_views(box, output_dxf_path=parent / "new" / "views.dxf")
        else:
            project_external_3d_file_to_2d(src, parent / "new")
    assert not (parent / "new").exists()


def test_late_competing_drawing_is_not_used_as_the_result(tmp_path, monkeypatch, box):
    src = export_3d_dxf(box, tmp_path / "model.dxf")
    original_run = pipeline.run_task
    competitor = tmp_path / "projected_2d.dxf"

    def run(task_dir, options):
        result = original_run(task_dir, options)
        competitor.write_bytes(b"another writer")
        return result

    monkeypatch.setattr(pipeline, "run_task", run)
    result = project_external_3d_file_to_2d(src, tmp_path)
    assert result["status"] == "passed"
    assert competitor.read_bytes() == b"another writer"
    published = Path(result["dxf_path"])
    assert published != competitor and not ezdxf.readfile(published).audit().has_errors
