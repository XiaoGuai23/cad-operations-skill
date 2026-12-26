"""End-to-end 3D generation, verification, and optional 3D->2D engineering sheet orchestration."""

from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
from typing import Any

from cad_skill_core.pipeline import PipelineOptions, run_task
from cad_skill_core.revision.common import sha256_file
from cad_skill_core.schema.io import save_spec

from .adapters import generate_autocad_3d_script, probe_3d_capabilities
from .exporters import (
    export_3d_dxf,
    export_binary_stl,
    export_glb,
    export_obj,
    export_step,
    render_isometric_png,
)
from .mesh_kernel import build_solid_mesh
from .models import Model3DSpec
from .projection import project_model3d_to_drawing_spec
from .verify import verify_3d_artifacts, write_audit_3d_reports


def load_model3d_spec(path: Path) -> Model3DSpec:
    def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("三维参数存在重复字段，请确认尺寸再生成模型。")
        return result

    def finite_number(token: str) -> float:
        from math import isfinite

        number = float(token)
        if not isfinite(number):
            raise ValueError("三维参数包含非有限数值。")
        return number

    raw = json.loads(
        Path(path).read_text(encoding="utf-8-sig"),
        object_pairs_hook=unique_fields,
        parse_constant=finite_number,
        parse_float=finite_number,
    )
    return Model3DSpec.model_validate(raw)


def _part_history(spec: Model3DSpec, mesh, out: Path) -> tuple[dict, Path | None]:
    """Offer editable design intent for supported inputs. Never infer features from triangles."""
    from importlib.util import find_spec
    from math import isclose
    from .sw_convert import convert_model3d
    from .sw_delivery import save_json
    from .sw_features import compile_features, rebuild

    try:
        tree = convert_model3d(spec.model_dump(mode="json", exclude_unset=True))
        active = compile_features(tree)
        state = "compiled"
        if find_spec("manifold3d") is not None:
            part = rebuild(tree)
            if not (isclose(part.plan["volume_mm3"], mesh.expected_volume_mm3, rel_tol=0.005, abs_tol=1e-7)
                    and all(isclose(a, b, rel_tol=1e-6, abs_tol=1e-5)
                            for a, b in zip(part.plan["bounds"], mesh.expected_bbox_mm))):
                return {"status": "skipped", "reason": "重建结果与原始体积或包围盒不一致。"}, None
            state = "rebuilt"
        path = save_json(out / "part.swmodel.json", tree)
    except FileExistsError:
        return {"status": "skipped", "reason": "已有同名工作树，已保留。"}, None
    except (ValueError, OverflowError, RuntimeError) as exc:
        return {"status": "skipped", "reason": str(exc)[:320]}, None
    return {"status": state, "file": path.name, "active_features": len(active)}, path


def run_3d_task(
    spec_3d: Model3DSpec,
    output_dir: Path,
    *,
    with_2d_sheet: bool = False,
    circle_segments: int = 64,
    run_native_cad: bool = False,
    driver_preference: str = "auto",
    render_lock=None,
) -> dict[str, Any]:
    """Generate 3D artifacts (.stl, .obj, .glb, model3d.dxf, iso.png, audit-3d.json) and optional 2D sheet."""

    if spec_3d.validation.missing or spec_3d.validation.conflicts:
        raise ValueError(
            f"cannot generate 3D model from incomplete or conflicting specification: "
            f"missing={spec_3d.validation.missing}, conflicts={spec_3d.validation.conflicts}"
        )

    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    spec_snapshot = out / "model-3d-spec.json"
    spec_snapshot.write_text(
        json.dumps(spec_3d.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    mesh = build_solid_mesh(spec_3d, circle_segments=circle_segments)

    stl_path = export_binary_stl(mesh, out / "model.stl", header_label=spec_3d.project.name)
    step_path = export_step(mesh, out / "model.step", part_name=spec_3d.project.name)
    obj_path = export_obj(mesh, out / "model.obj", object_name=spec_3d.body.kind)
    glb_path = export_glb(mesh, out / "model.glb", name=spec_3d.project.name)
    dxf3d_path = export_3d_dxf(mesh, out / "model3d.dxf")
    iso_png_path = render_isometric_png(
        mesh,
        out / "iso.png",
        title=spec_3d.project.drawing_number or spec_3d.body.kind,
        render_lock=render_lock,
    )
    scr_path = out / "autocad-3d.scr"
    scr_path.write_text(
        generate_autocad_3d_script(spec_3d, Path("model3d.dwg")),
        encoding="utf-8-sig",
    )

    audit_report = verify_3d_artifacts(
        spec_3d,
        stl_path=stl_path,
        glb_path=glb_path,
        dxf3d_path=dxf3d_path,
        step_path=step_path,
        expected_volume_mm3=mesh.expected_volume_mm3,
        expected_bbox_mm=mesh.expected_bbox_mm,
    )
    audit_json_path = out / "audit-3d.json"
    audit_md_path = out / "audit-3d-report.md"
    write_audit_3d_reports(
        audit_report,
        audit_json_path,
        audit_md_path,
        project_name=spec_3d.project.name,
    )

    published_files = [
        spec_snapshot,
        step_path,
        stl_path,
        obj_path,
        glb_path,
        dxf3d_path,
        iso_png_path,
        scr_path,
        audit_json_path,
        audit_md_path,
    ]
    history = {"status": "skipped"}
    if audit_report.status == "passed":
        history, project = _part_history(spec_3d, mesh, out)
        if project:
            published_files.append(project)
    artifacts = [
        {
            "name": p.name,
            "path": str(p.resolve()),
            "size": p.stat().st_size,
            "sha256": sha256_file(p),
        }
        for p in published_files
    ]

    sheet_2d_summary: dict[str, Any] | None = None
    native_cad_summary: dict[str, Any] = {"status": "disabled"}
    overall_status = audit_report.status

    if run_native_cad and audit_report.status == "passed":
        from cad_skill_core.cad_drivers import NativeJobRequest, execute_native_cad_job

        native_res = execute_native_cad_job(
            NativeJobRequest(
                job_kind="build-3dsolid",
                output_dir=out,
                task_work_dir=out / "work_native",
                script_text=scr_path.read_text(encoding="utf-8-sig"),
                output_stem="model3d",
                driver_preference=driver_preference,  # type: ignore[arg-type]
            )
        )
        native_cad_summary = native_res.to_dict()
        for out_file in native_res.outputs:
            if out_file.is_file():
                artifacts.append(
                    {
                        "name": out_file.name,
                        "path": str(out_file.resolve()),
                        "size": out_file.stat().st_size,
                        "sha256": sha256_file(out_file),
                    }
                )
        if native_res.status == "failed":
            overall_status = "failed"

    if with_2d_sheet and audit_report.status == "passed":
        sheet_task_dir = out / "sheet_2d"
        (sheet_task_dir / "input").mkdir(parents=True, exist_ok=True)
        (sheet_task_dir / "work").mkdir(parents=True, exist_ok=True)
        # Copy 3D spec into input/ for provenance record
        (sheet_task_dir / "input" / "model-3d-spec.md").write_text(
            f"# {spec_3d.project.name}\nProjected from 3D {spec_3d.body.kind}\n",
            encoding="utf-8",
        )
        spec_2d = project_model3d_to_drawing_spec(spec_3d)
        save_spec(spec_2d, sheet_task_dir / "work" / "drawing-spec.json")
        if render_lock is not None:
            with render_lock:
                res_2d = run_task(sheet_task_dir, PipelineOptions(run_autocad=False))
        else:
            res_2d = run_task(sheet_task_dir, PipelineOptions(run_autocad=False))
        audit_2d = json.loads(res_2d.audit_path.read_text(encoding="utf-8"))
        # Copy primary 2D outputs to top-level with distinct 2d-* names for single-folder convenience
        for src_name, dst_name in (
            ("drawing.dxf", "sheet2d.dxf"),
            ("drawing.svg", "sheet2d.svg"),
            ("drawing.png", "sheet2d.png"),
            ("audit.json", "sheet2d-audit.json"),
        ):
            cand = sheet_task_dir / "output" / src_name
            if cand.is_file():
                dst = out / dst_name
                dst.write_bytes(cand.read_bytes())
                artifacts.append(
                    {
                        "name": dst.name,
                        "path": str(dst.resolve()),
                        "size": dst.stat().st_size,
                        "sha256": sha256_file(dst),
                    }
                )
        sheet_2d_summary = {
            "status": res_2d.status,
            "views": spec_2d.requirements.views,
            "scale": spec_2d.sheet.scale,
            "audit_summary": audit_2d.get("summary", {}),
        }
        if res_2d.status == "failed":
            overall_status = "failed"

    return {
        "status": overall_status,
        "audit_3d": {
            "status": audit_report.status,
            "watertight": audit_report.watertight,
            "open_boundary_edges": audit_report.open_boundary_edges,
            "degenerate_faces": audit_report.degenerate_faces,
            "triangle_count": audit_report.triangle_count,
            "vertex_count": audit_report.vertex_count,
            "actual_volume_mm3": audit_report.actual_volume_mm3,
            "expected_volume_mm3": audit_report.expected_volume_mm3,
            "volume_rel_error": audit_report.volume_rel_error,
            "actual_spans_mm": list(audit_report.actual_spans_mm),
            "issues": [asdict(i) for i in audit_report.issues],
        },
        "sheet_2d": sheet_2d_summary,
        "native_cad": native_cad_summary,
        "feature_tree": history,
        "capabilities": probe_3d_capabilities(skip_native=not run_native_cad),
        "artifacts": artifacts,
        "iso_png_path": iso_png_path,
    }
